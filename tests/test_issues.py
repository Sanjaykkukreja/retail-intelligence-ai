"""Issues: one thread per problem, with its fix, actions, hand-overs, status, forwarding and history."""
import shutil

import pytest

from retail_intel import db
from retail_intel.actions import decide
from retail_intel.platform import action_engine as ae, cases, issues, scheduler
from retail_intel.platform.catalog import active_agents, load_client
from retail_intel.platform.state import STATE_TABLES


@pytest.fixture()
def env(world, tmp_path):
    p = tmp_path / "iss.db"
    shutil.copy(world["db_path"], p)
    conn = db.connect(p)
    client = load_client()
    agents = active_agents(client)
    scheduler.run_routine(conn, client, agents, "manual", "test")          # the routine raises its work
    return conn, client, agents


def test_one_thread_per_problem(env):
    conn, _, agents = env
    df = issues.list_issues(conn, agents).set_index("key")
    assert df.index.is_unique
    stuck = df.loc[[k for k in df.index if k.startswith("paid_not_dispatched")][0]]
    assert stuck["owner"] == "revenue_assurance" and stuck["handovers"] >= 1 and stuck["actions"] >= 1
    # the late PO for the out-of-stock face wash belongs to that stockout; the other late POs form their own thread
    face = df.loc[[k for k in df.index if k.startswith("stockout:8901000104729")][0]]
    late = df.loc["wl:overdue_pos"]
    assert late["actions"] == 5 and "Purchase orders past" in late["title"]
    assert face["actions"] >= 1
    acts = ae.list_actions(conn)
    assert acts["issue_key"].notna().all()                                   # every action is filed under an issue


def test_status_follows_decisions(env):
    conn, _, agents = env
    df = issues.list_issues(conn, agents).set_index("key")
    key = [k for k in df.index if k.startswith("dispatched_not_billed")][0]
    assert df.loc[key, "status"] == "waiting for you" and "Approve the proposed fix" in df.loc[key, "next_step"]
    decide(conn, int(df.loc[key, "rec_id"]), True, by="asha@brand.in")
    assert issues.list_issues(conn, agents).set_index("key").loc[key, "status"] == "in progress"
    for aid in ae.list_actions(conn, "proposed").query("issue_key == 'wl:overdue_pos'")["id"]:
        ae.approve(conn, int(aid), "asha@brand.in", mailer=ae.Mailer())
    assert issues.list_issues(conn, agents).set_index("key").loc["wl:overdue_pos", "status"] == "in progress"


def test_forward_moves_the_issue_and_the_agent_sees_it(env):
    conn, _, agents = env
    out = issues.forward(conn, "wl:overdue_pos", "customer_care", "asha@brand.in", "tell waiting customers", agents)
    row = issues.list_issues(conn, agents).set_index("key").loc["wl:overdue_pos"]
    assert row["owner"] == "customer_care"
    inbox = cases.list_cases(conn, to_agent="customer_care")
    assert out["case_id"] in set(inbox["id"])                                # lands in the receiving agent's inbox
    hist = issues.get(conn, "wl:overdue_pos", agents)["history"]
    assert (hist["event"] == "forwarded").any() and (hist["actor"] == "asha@brand.in").any()
    with pytest.raises(ValueError):
        issues.forward(conn, "wl:overdue_pos", "customer_care", "x", "", agents)   # already there
    with pytest.raises(ValueError):
        issues.forward(conn, "wl:overdue_pos", "nobody", "x", "", agents)


def test_dismiss_resolve_reopen(env):
    conn, _, agents = env
    key = "wl:aged_stock_markdowns"
    issues.set_status(conn, key, "dismissed", "asha@brand.in", "not now")
    assert issues.list_issues(conn, agents).set_index("key").loc[key, "status"] == "dismissed"
    assert key not in set(issues.list_issues(conn, agents, include_closed=False)["key"])
    issues.set_status(conn, key, None, "asha@brand.in")
    assert issues.list_issues(conn, agents).set_index("key").loc[key, "status"] == "waiting for you"
    with pytest.raises(ValueError):
        issues.set_status(conn, key, "maybe", "x")
    assert STATE_TABLES["issue_state"] == "replace" and STATE_TABLES["issue_events"] == "append"


def test_detail_has_everything(env):
    conn, _, agents = env
    key = [k for k in issues.list_issues(conn, agents)["key"] if k.startswith("paid_not_dispatched")][0]
    g = issues.get(conn, key, agents)
    assert g["rec"] is not None and g["finding"] is not None and g["question"] is not None
    assert len(g["actions"]) >= 1 and len(g["handovers"]) >= 1
    assert {"raised"} <= set(g["history"]["event"])


def test_counts_agree_everywhere_and_critical_first(env):
    """The decisions tile, the Issues page and the role pages count the same thing; critical issues lead."""
    from retail_intel.kpis.overview import high_findings, open_decisions
    conn, _, agents = env
    df = issues.list_issues(conn, agents)
    assert open_decisions(conn) == int((df["status"] == "waiting for you").sum())
    assert high_findings(conn) == int(df[df["status"].isin(issues.OPEN)]["critical"].sum())
    waiting = df[df["status"] == "waiting for you"]
    assert list(waiting["critical"]) == sorted(waiting["critical"], reverse=True)       # critical first
    assert waiting["critical"].any()


def test_role_tiles_lead_somewhere(env):
    from retail_intel.platform import home
    _, _, agents = env
    assert home.tile_target("open_decisions", agents, here="replenishment")[:2] == \
        ("Decisions", {"iss_view": "Waiting for you", "iss_role": "replenishment"})
    page, state, link = home.tile_target("mtd_margin_pct", agents, here="chief_of_staff")
    assert page == "Role dashboards" and state["dash_agent"] == "margin_control" and link == "Open"
    page, state, link = home.tile_target("mtd_margin_pct", agents, here="margin_control", label="Margin")
    assert page == "Ask an agent" and link == "Ask why" and "Margin" in state["ask_prefill"]
