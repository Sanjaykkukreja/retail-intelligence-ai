"""The Today page as data: the owner's tiles, the story, what needs a decision, what is coming."""
import shutil

import pytest

from retail_intel import db
from retail_intel.metrics.margin import month_margin
from retail_intel.platform import home
from retail_intel.platform.catalog import active_agents, load_client
from retail_intel.platform.state import STATE_TABLES


@pytest.fixture()
def conn(world, tmp_path):
    p = tmp_path / "home.db"
    shutil.copy(world["db_path"], p)
    return db.connect(p)


@pytest.fixture(scope="module")
def client():
    return load_client()


def test_tiles_default_choose_reset_and_are_saved_permanently(conn, client):
    agents = active_agents(client)
    site_only = [home.NO_PNL_SWAP.get(n, n) for n in home.DEFAULT_TILES]       # the test data has no P&L costs
    assert home.get_tiles(conn) == site_only and len(home.tiles(conn, agents)) == 6
    picked = home.set_tiles(conn, ["aged_stock_value", "not_a_kpi", "mtd_margin_pct", "aged_stock_value"] +
                            home.DEFAULT_TILES)
    assert picked[:2] == ["aged_stock_value", "mtd_margin_pct"] and len(picked) == home.MAX_TILES   # unknown, dupes dropped
    assert [t["name"] for t in home.tiles(conn, agents)] == picked
    assert home.set_tiles(conn, None) == site_only                                                # reinstate defaults
    assert STATE_TABLES.get("ui_prefs") == "replace"                                              # survives restarts


def test_margin_tile_says_how_far_from_target(conn, client):
    t = next(x for x in home.tiles(conn, active_agents(client)) if x["name"] == "mtd_margin_pct")
    assert "under the 55% target" in t["note"] and t["tone"] == "bad"


def test_story_numbers_come_from_the_checks(conn, client):
    s = home.story(conn, client, active_agents(client))
    text = "".join(t for t, _ in s["segments"])
    mm = month_margin(conn)
    assert f"Rs {mm['projected_gap_to_target_inr']:,.0f} short" in text
    assert "Makeup is shrinking" in text and "like for like" in text
    assert all(agent in {"chief_of_staff", "margin_control"} for _, agent in s["follow_ups"])


def test_needs_you_biggest_first_and_actions_included(conn, client):
    from retail_intel.platform import action_engine as ae
    agents = active_agents(client)
    ae.propose(conn, client, "margin_control", "markdown_offer", {"days": 30})
    items = home.needs_you(conn, agents, n=0)
    impacts = [i["impact"] for i in items if i["impact"] is not None]
    assert impacts == sorted(impacts, reverse=True)
    assert any(i["kind"] == "action" for i in items)


def test_looking_ahead(conn, client):
    a = home.ahead(conn, client)
    assert a["month_margin"]["on_track"] is False
    assert len(a["late_pos"]) == 6 and a["late_pos"]["out_of_stock_now"].astype(bool).any()
    assert a["aged_value"] > 0 and a["aged_top_category"]
