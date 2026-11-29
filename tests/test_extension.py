"""Time passes: six more days of trading (24-29 Nov) on top of the demo, and the agents run again. Checks how issues
behave over time: one issue per kind of problem, items tracked inside it (new / cleared / still there), an actioned
issue that gains a few new items stays actioned but says so, one that gains many reopens, a stockout that ends closes
itself, and a new problem arrives as a new issue."""
import json
import shutil

import pytest

from retail_intel import db
from retail_intel.pipeline import run_pipeline
from retail_intel.platform import action_engine as ae, issues, scheduler
from retail_intel.platform.catalog import active_agents, load_client
from retail_intel.synth.extend_days import extend, last_day


@pytest.fixture(scope="module")
def story(world, tmp_path_factory):
    root = tmp_path_factory.mktemp("ext")
    src, truth, dbp = root / "source", root / "truth", root / "x.db"
    shutil.copytree(world["src"], src)
    shutil.copytree(world["truth_dir"], truth)
    shutil.copy(world["db_path"], dbp)
    client, conn = load_client(), db.connect(dbp)
    agents = active_agents(client)
    scheduler.run_routine(conn, client, agents, "manual", "test")                    # the agents on 23 Nov
    before = issues.list_issues(conn, agents).set_index("key")
    issues.send_to_person(conn, client, "paid_not_dispatched:all", "ramesh@glowbasket.in", "Ramesh", "Dispatch today.",
                          "owner", agents, reminder_on="2026-12-05", mailer=ae.Mailer())      # the owner acts
    for aid in issues.get(conn, "wl:overdue_pos", agents)["prepared"]["id"]:
        issues.send_prepared(conn, "wl:overdue_pos", int(aid), "owner", mailer=ae.Mailer())
    issues.remind(conn, "dispatched_not_billed:all", "2026-12-05", "owner")
    conn.close()
    planted = extend(src, truth)                                                      # six days pass
    assert run_pipeline(src, dbp, overrides_path=None)["status"] == "ok"
    conn = db.connect(dbp)
    run = scheduler.run_routine(conn, client, agents, "manual", "test")              # the agents on 29 Nov
    after = issues.list_issues(conn, agents).set_index("key")
    yield dict(conn=conn, agents=agents, before=before, after=after, planted=planted, run=run, src=src, truth=truth)
    conn.close()


def test_six_days_added_once(story):
    assert story["planted"]["added_days"] == 6 and last_day(story["src"]) == extend.__defaults__[0]
    assert extend(story["src"], story["truth"])["added_days"] == 0                  # running again adds nothing
    assert json.loads((story["truth"] / "extension.json").read_text())["new_stuck"]


def test_stuck_orders_one_issue_with_items_tracked(story):
    s = issues.item_changes(story["conn"], "paid_not_dispatched:all")
    assert story["before"].loc["paid_not_dispatched:all", "latest_items"] == 73
    assert s["now"] == 51 and s["cleared_since_action"] == 30 and s["still_from_before"] == 43
    assert s["new_since_action"] == 8                          # planted stuck orders that are now past the 4-day rule
    row = story["after"].loc["paid_not_dispatched:all"]
    assert row["status"] == "actioned" and row["next_step"].startswith("8 new since you acted")   # below the bar


def test_many_new_items_reopen_an_actioned_issue(story):
    s = issues.item_changes(story["conn"], "wl:overdue_pos")
    assert (s["now"], s["new_since_action"], s["cleared_since_action"]) == (9, 5, 2)
    assert story["after"].loc["wl:overdue_pos", "status"] == "open"
    ev = issues.get(story["conn"], "wl:overdue_pos", story["agents"])["history"]
    assert ev["note"].str.contains("5 new since it was actioned").any()


def test_ended_stockout_closes_itself_and_new_problems_arrive(story):
    a = story["after"]
    assert a.loc["stockout:8901000104729", "status"] == "closed"                      # face wash PO landed 27 Nov
    assert a.loc["stockout:8901000104729", "next_step"].startswith("Back in stock")
    assert "stockout:8901000104729" in story["before"].index
    new = set(a.index) - set(story["before"].index)
    assert any(k.startswith("stockout:") for k in new)                               # a new stockout is a new issue
    assert a.loc["dispatched_not_billed:all", "status"] == "actioned"
    assert issues.item_changes(story["conn"], "dispatched_not_billed:all")["cleared_since_action"] == 20


def test_the_live_demo_qualifies_for_the_extra_days(monkeypatch):
    """The start-up check that adds the days must be true for the demo (it once compared the id to 'demo', but the
    demo client's id is 'glowbasket', so the days were never added) and false for a real client."""
    from retail_intel.platform.catalog import is_demo, load_client
    monkeypatch.delenv("CLIENT_CONFIG", raising=False)
    monkeypatch.delenv("CLIENT_CONFIG_TOML", raising=False)
    assert is_demo() and load_client().name == "GlowBasket (demo)"
    monkeypatch.setenv("CLIENT_CONFIG_TOML", 'id = "real"')
    assert not is_demo()
    src = (__import__("pathlib").Path(__file__).resolve().parents[1] / "app/streamlit_app.py").read_text()
    assert "_is_demo()" in src and '_lc().id == "demo"' not in src
