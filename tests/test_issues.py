"""Issues: one thread per problem with a stable identity; the four actions (ask the agent, send to a person, remind,
close); Open / Actioned / Closed buckets; reminders; every run snapshots the numbers, closes what is gone and reopens
what got worse."""
import shutil
from datetime import date, timedelta

import pandas as pd
import pytest

from retail_intel import db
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
    scheduler.run_routine(conn, client, agents, "manual", "test")          # the routine raises work and snapshots
    return conn, client, agents


def _row(conn, agents, key):
    return issues.list_issues(conn, agents).set_index("key").loc[key]


def _key(conn, agents, prefix):
    return [k for k in issues.list_issues(conn, agents)["key"] if k.startswith(prefix)][0]


def test_one_stable_issue_per_problem_with_first_seen_date(env):
    conn, _, agents = env
    df = issues.list_issues(conn, agents).set_index("key")
    assert df.index.is_unique
    assert "paid_not_dispatched:all" in df.index                          # no date in the key: same issue every day
    stuck = df.loc["paid_not_dispatched:all"]
    assert stuck["first_seen"] == "2026-11-23" and stuck["status"] == "open" and stuck["latest_items"] == 73
    assert df.loc["wl:overdue_pos", "prepared"] == 5 and "Purchase orders past" in df.loc["wl:overdue_pos", "title"]
    assert issues.issue_key_of("stockout:8901000104729:2026-11-21") == "stockout:8901000104729"
    assert ae.list_actions(conn)["issue_key"].notna().all()


def test_send_to_a_person_moves_it_to_actioned_with_data_and_reminder(env):
    conn, client, agents = env
    out = issues.send_to_person(conn, client, "paid_not_dispatched:all", "ramesh@glowbasket.in", "Ramesh",
                                "Please dispatch these today.", "asha@brand.in", agents,
                                reminder_on=issues.default_reminder("paid_not_dispatched:all"), mailer=ae.Mailer())
    assert out["status"] == "sent"
    a = ae.get(conn, out["id"])
    assert a["to_email"] == "ramesh@glowbasket.in" and a["items"] == 73 and a["attachment_csv"]   # the 73 rows go along
    r = _row(conn, agents, "paid_not_dispatched:all")
    assert r["status"] == "actioned" and r["actioned_items"] == 73 and r["reminder_on"] and not r["reminder_due"]
    with pytest.raises(ValueError):
        issues.send_to_person(conn, client, "paid_not_dispatched:all", "not-an-email", "", "x", "a", agents)


def test_reminders_and_filters(env):
    conn, _, agents = env
    past = (date.today() - timedelta(days=1)).isoformat()
    issues.remind(conn, "wl:overdue_pos", past, "asha@brand.in", "chase vendors")
    r = _row(conn, agents, "wl:overdue_pos")
    assert r["status"] == "actioned" and r["reminder_due"] and "Reminder due" in r["next_step"]
    assert issues.counts(conn, agents)["reminder_due"] == 1
    issues.remind(conn, "wl:overdue_pos", None, "asha@brand.in")                 # remove the reminder
    r = _row(conn, agents, "wl:overdue_pos")
    assert r["status"] == "actioned" and pd.isna(r["reminder_on"]) and not r["reminder_due"]


def test_close_needs_a_note_and_reopen(env):
    conn, _, agents = env
    with pytest.raises(ValueError):
        issues.close(conn, "wl:aged_stock_markdowns", "  ", "asha@brand.in")
    issues.close(conn, "wl:aged_stock_markdowns", "marked down in Shopify", "asha@brand.in")
    r = _row(conn, agents, "wl:aged_stock_markdowns")
    assert r["status"] == "closed" and r["next_step"] == "marked down in Shopify"
    assert "wl:aged_stock_markdowns" not in set(issues.list_issues(conn, agents, include_closed=False)["key"])
    issues.reopen(conn, "wl:aged_stock_markdowns", "asha@brand.in")
    assert _row(conn, agents, "wl:aged_stock_markdowns")["status"] == "open"


def test_ask_the_agent_keeps_the_reply_and_another_agent_takes_over(env):
    conn, _, agents = env
    key = _key(conn, agents, "dispatched_not_billed")
    issues.record_agent_reply(conn, key, "revenue_assurance", "which are COD?", "31 of 48 are COD.", "asha@brand.in", agents)
    g = issues.get(conn, key, agents)
    assert (g["history"]["event"] == "agent replied").any() and g["issue"]["status"] == "open"
    issues.record_agent_reply(conn, key, "customer_care", "tell customers", "Drafted replies.", "asha@brand.in", agents)
    assert _row(conn, agents, key)["owner"] == "customer_care"
    assert len(cases.list_cases(conn, to_agent="customer_care")) >= 1          # lands in that agent's inbox


def test_prepared_actions_send_or_discard(env):
    conn, _, agents = env
    prep = issues.get(conn, "wl:overdue_pos", agents)["prepared"]
    issues.discard_prepared(conn, "wl:overdue_pos", int(prep.iloc[0]["id"]), "asha@brand.in")
    assert _row(conn, agents, "wl:overdue_pos")["status"] == "open"           # discarding is not acting
    issues.send_prepared(conn, "wl:overdue_pos", int(prep.iloc[1]["id"]), "asha@brand.in", mailer=ae.Mailer())
    r = _row(conn, agents, "wl:overdue_pos")
    assert r["status"] == "actioned" and r["reminder_on"]


def test_every_run_closes_what_is_gone_and_reopens_what_got_worse(env):
    conn, client, agents = env
    issues.remind(conn, "wl:overdue_pos", "2099-01-01", "asha@brand.in")
    conn.execute("update issue_state set actioned_items = 2 where key = 'wl:overdue_pos'")   # 6 now: 3x worse
    key = _key(conn, agents, "dispatched_not_billed")
    issues.remind(conn, key, "2099-01-01", "asha@brand.in")
    conn.execute("update findings set is_current = 0 where id like 'dispatched_not_billed:%'")    # problem gone
    conn.commit()
    out = issues.refresh(conn, client, agents)
    assert out["reopened"] >= 1 and out["auto_closed"] >= 1
    assert _row(conn, agents, "wl:overdue_pos")["status"] == "open"
    gone = _row(conn, agents, key)
    assert gone["status"] == "closed" and "No longer detected" in gone["next_step"]
    snaps = db.read(conn, "select * from issue_snapshots where key = 'paid_not_dispatched:all'")
    assert len(snaps) == 1 and snaps.iloc[0]["items"] == 73
    for t in ("issue_state", "issue_snapshots", "issue_events"):
        assert t in STATE_TABLES


def test_counts_agree_everywhere_and_critical_first(env):
    from retail_intel.kpis.overview import high_findings, open_decisions
    conn, _, agents = env
    df = issues.list_issues(conn, agents)
    assert open_decisions(conn) == int(((df["status"] == "open") | df["reminder_due"]).sum())
    assert high_findings(conn) == int((df["critical"] & (df["status"] == "open")).sum())
    op = df[df["status"] == "open"]
    assert list(op["critical"]) == sorted(op["critical"], reverse=True) and op["critical"].any()


def test_data_rows_for_one_tap_review(env):
    conn, client, agents = env
    assert len(issues.data_rows(conn, client, "paid_not_dispatched:all")) == 73
    assert len(issues.data_rows(conn, client, "wl:overdue_pos")) == 6


def test_role_tiles_lead_somewhere(env):
    from retail_intel.platform import home
    _, _, agents = env
    assert home.tile_target("open_decisions", agents, here="replenishment")[:2] == \
        ("Decisions", {"iss_view": "Open", "iss_role": "replenishment"})
    page, state, link = home.tile_target("mtd_margin_pct", agents, here="chief_of_staff")
    assert page == "Role dashboards" and state["dash_agent"] == "margin_control" and link == "Open"
    page, state, link = home.tile_target("mtd_margin_pct", agents, here="margin_control", label="Margin")
    assert page == "Ask an agent" and link == "Ask why" and "Margin" in state["ask_prefill"]


def test_actions_taken_summary(env):
    """The 'Actions taken' tab: what people did, on which issue, the expected effect and when to judge it."""
    conn, client, agents = env
    issues.send_to_person(conn, client, "paid_not_dispatched:all", "ramesh@glowbasket.in", "Ramesh", "Dispatch today.",
                          "asha@brand.in", agents, reminder_on="2099-01-01", mailer=ae.Mailer())
    issues.close(conn, "wl:aged_stock_markdowns", "done in Shopify", "asha@brand.in")
    sm = issues.actions_taken(conn, agents, 7)
    assert sm["issues"] == 2 and sm["closed"] == 1
    row = sm["rows"].set_index("key").loc["paid_not_dispatched:all"]
    assert row["actions"][0][2] == "Sent to a person" and row["actions"][0][1] == "asha@brand.in"
    assert row["review_on"] and row["expected_text"]                   # expected effect booked at the action
    assert sm["by_type"] == {"Sent to a person": 1, "Closed": 1}


def test_closing_twice_is_refused_and_a_reminder_brings_a_closed_issue_back(env):
    conn, _, agents = env
    issues.close(conn, "wl:aged_stock_markdowns", "done in Shopify", "asha@brand.in")
    with pytest.raises(ValueError):
        issues.close(conn, "wl:aged_stock_markdowns", "again", "asha@brand.in")
    closes = conn.execute("select count(*) from issue_events where key='wl:aged_stock_markdowns' and event='closed'").fetchone()[0]
    assert closes == 1
    issues.remind(conn, "wl:aged_stock_markdowns", "2099-01-01", "asha@brand.in")
    r = _row(conn, agents, "wl:aged_stock_markdowns")
    assert r["status"] == "actioned" and r["reminder_on"] == "2099-01-01"


def test_every_issue_gets_a_short_number_that_never_changes(env):
    conn, client, agents = env
    df = issues.list_issues(conn, agents)
    nums = df.set_index("key")["num"]
    assert nums.notna().all() and nums.is_unique and set(nums) == set(range(1, len(df) + 1))
    oldest = df.sort_values(["first_seen", "key"]).iloc[0]
    assert oldest["num"] == 1                                             # numbered oldest first
    assert issues.prefix_of(client) == "GB" and issues.ref(12, "GB") == "GB-12" and issues.ref(None, "GB") == ""
    key = "paid_not_dispatched:all"
    n = int(nums[key])
    issues.close(conn, key, "dispatched", "asha@brand.in")                # closing and reopening keeps the number
    issues.reopen(conn, key, "asha@brand.in", "back again")
    assert int(_row(conn, agents, key)["num"]) == n
    for text in (f"GB-{n}", f"gb {n}", f"#{n}", str(n)):
        assert issues.key_for_ref(conn, text) == key
    assert issues.key_for_ref(conn, "GB-9999") is None and issues.key_for_ref(conn, "stuck") is None
    out = issues.send_to_person(conn, client, key, "ramesh@glowbasket.in", "Ramesh", "Please look.", "a", agents,
                                mailer=ae.Mailer())
    assert f"GB-{n} · " in ae.get(conn, out["id"])["subject"]            # the email subject carries it
    assert "issue_numbers" in STATE_TABLES                               # survives restarts like the rest
