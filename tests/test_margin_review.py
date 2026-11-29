"""Margin control and the business review, checked against what was planted in the synthetic data:
approved offers vs unapproved discounts, the month's margin vs target, aged-stock markdowns by product type, the
closed loop (an approved markdown becomes an approved offer), growth vs last year and fair month-on-month."""
import calendar
import shutil
from datetime import date

import pytest

from retail_intel import db
from retail_intel.metrics import business_review as br
from retail_intel.metrics.common import as_of, shift
from retail_intel.metrics.margin import aged_stock_markdowns, discount_compliance, month_margin
from retail_intel.platform import action_engine as ae
from retail_intel.platform.catalog import active_agents, load_client
from retail_intel.platform.playbooks import run_playbooks


@pytest.fixture()
def tdb(world, tmp_path):
    p = tmp_path / "m.db"
    shutil.copy(world["db_path"], p)
    return str(p)


@pytest.fixture(scope="module")
def client():
    return load_client()


def test_approved_offers_are_not_leakage(world):
    """The 4 leaky SKUs with an approved clearance offer are 'approved'; the others are 'deeper than approved'."""
    conn, t = world["conn"], world["truth"]["commercial"]
    a = as_of(conn)
    skus = discount_compliance(conn, shift(a, -27), a)["skus"]
    status = dict(zip(skus["master_sku_id"].astype(str), skus["status"]))
    assert all(status.get(b) == "approved" for b in t["approved_leaky"])
    assert all(status.get(b) in ("deeper than approved", "not approved") for b in t["unapproved_leaky"])


def test_month_margin_projection_and_lever(world):
    conn = world["conn"]
    m = month_margin(conn)
    a = date.fromisoformat(m["as_of"])
    assert m["days_left"] == calendar.monthrange(a.year, a.month)[1] - a.day
    r = conn.execute("""select sum(taxable_value), sum(taxable_value - cogs) from fact_order_line
                        where recognized = 1 and order_date between ? and ?""", (shift(m["as_of"], -6), m["as_of"])).fetchone()
    proj_s = m["mtd_sales_ex_gst"] + r[0] / 7 * m["days_left"]
    assert abs(m["projected_month_sales"] - proj_s) < 2
    assert m["on_track"] is False and m["projected_gap_to_target_inr"] > 0
    assert "enough to close the gap" in m["levers"][0]           # unapproved discounts exceed the gap in the demo


def test_aged_stock_follows_the_threshold_per_product_type(world, client):
    df = aged_stock_markdowns(world["conn"], client.policy_for)
    assert len(df)
    for _, r in df.iterrows():
        pol = client.policy_for(r["category"])
        assert r["threshold_days"] == pol["markdown_after_days"]
        no_sales = r["days_of_cover"] is None or r["days_of_cover"] != r["days_of_cover"]     # None / NaN
        assert no_sales or r["days_of_cover"] > r["threshold_days"]
        if r["margin_after_discount_pct"] == r["margin_after_discount_pct"] and r["suggested_discount_pct"] > 0:
            assert r["margin_after_discount_pct"] >= pol["markdown_floor_margin_pct"] - 0.5
    assert client.policy_for("Makeup")["markdown_after_days"] == 120     # configurable by product type


def test_an_approved_markdown_becomes_an_approved_offer(tdb, client):
    conn = db.connect(tdb)
    before = conn.execute("select count(*) from fact_offers").fetchone()[0]
    a = ae.propose(conn, client, "margin_control", "markdown_offer", {"days": 30})
    assert a["status"] == "proposed"                                # medium risk: always waits for approval
    done = ae.approve(conn, a["id"], "owner", mailer=ae.Mailer())
    assert done["status"] == "sent"
    assert list(ae.events(conn, a["id"])["event"]) == ["proposed", "approved", "sent", "applied"]
    assert conn.execute("select count(*) from fact_offers").fetchone()[0] == before + int(done["items"])
    left, _ = ae.worklist_rows(conn, client, "aged_stock_markdowns")
    assert left.empty                                               # not proposed again tomorrow


def test_daily_margin_playbooks_run_once(tdb, client):
    conn = db.connect(tdb)
    agents = active_agents(client)
    log = run_playbooks(conn, client, agents, ae.Mailer())
    mine = log[log["agent"] == "margin_control"]
    assert {"call_out_unapproved_discounts", "mark_down_aged_stock", "month_margin_below_target"} <= set(mine["playbook"])
    callout = ae.list_actions(conn, agent="margin_control")
    assert set(callout["to_key"]) == {"people:merchandiser"}
    again = run_playbooks(conn, client, agents, ae.Mailer())
    assert not again["new"].any()


def test_growth_vs_last_year_recovers_the_planted_ranking(world, client):
    """Like-for-like growth over the year ranks categories as planted, and the shrinking one is negative."""
    conn, g = world["conn"], world["truth"]["commercial"]["growth"]
    df, ev = br.daily_sales(conn), br.event_map(client.events())
    first = conn.execute("select min(order_date) from fact_order_line").fetchone()[0]
    last = shift(first, 363)
    got = {c: br.compare(df, ev, first, last, c)["like_for_like_pct"] for c in g}
    assert sorted(got, key=got.get) == sorted(g, key=g.get)
    assert got["Makeup"] < 0 < got["Haircare"]
    for c in g:                                                     # billing basis vs order basis: within 10 points
        assert abs(got[c] - 100 * g[c]) < 10, (c, got[c], g[c])


def test_month_on_month_only_between_comparable_months(world, client):
    m = br.monthly(world["conn"], client).set_index("month")
    nov, octo = m.loc["2026-11"], m.loc["2026-10"]
    assert nov["status"] == "festive" and nov["mom_per_day_pct"] != nov["mom_per_day_pct"]      # NaN: not shown
    assert "not comparable" in nov["mom_note"]
    assert "calendar shift" in octo["yoy_note"]                    # Diwali was in October last year
    normal = m[(m["status"] == "normal") & (m["mom_note"] == "")]
    assert len(normal) >= 6 and normal["mom_per_day_pct"].notna().all()


def test_category_scorecard_and_review(world, client):
    r = br.business_review(world["conn"], client)
    cards = r["categories"]
    assert set(cards["verdict"]) <= {"growing", "flat", "declining", "no history"}
    assert "Makeup" in r["declining"] and "Skincare" in r["growing"]
    assert cards["days_of_cover"].notna().all()
    assert r["challenges"] and r["challenges"][0].startswith("Month margin projected")
    assert r["month_to_date"]["note"].startswith("Not like for like")   # Diwali this year vs a sale last year
