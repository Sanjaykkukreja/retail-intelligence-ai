"""The multi-channel demo: marketplaces and quick commerce, the P&L to EBITDA, customers and the website funnel, and
the demo reset. Built on the small website (same seed as the main tests) plus the four channels, so the website
checks can be compared with the website-only world."""
import json
import shutil

import pandas as pd
import pytest

from retail_intel import db
from retail_intel.config import SynthConfig
from retail_intel.metrics import customers, pnl, sales
from retail_intel.pipeline import run_pipeline
from retail_intel.platform.catalog import load_client
from retail_intel.synth.generate import generate


@pytest.fixture(scope="module")
def multi(tmp_path_factory):
    root = tmp_path_factory.mktemp("multi")
    src, truth, dbp = root / "source", root / "truth", root / "m.db"
    t = generate(src, truth, SynthConfig(channels=True))
    r = run_pipeline(src, dbp, overrides_path=None)
    assert r["status"] == "ok", r.get("blockers")
    conn = db.connect(dbp)
    yield dict(conn=conn, truth=t, src=src, truth_dir=truth, db=dbp, root=root)
    conn.close()


def test_channels_are_added_and_the_website_checks_do_not_change(multi, world):
    c, w = multi["conn"], world["conn"]
    ch = db.read(c, "select channel, sum(net_revenue) v, sum(channel_orders) o from fact_order_line group by 1").set_index("channel")
    assert set(ch.index) == {"website", "amazon", "nykaa", "flipkart", "quick_commerce"}
    assert ch.loc["website", "o"] == 0 and (ch.drop("website")["o"] > 0).all()
    assert 6.0e7 < ch.loc["amazon", "v"] < 7.5e7                       # about Rs 7 Cr a year less returns
    # the warehouse and order-to-cash checks look at website orders only: same answers as the website-only world
    q = "select sum(paid_not_dispatched), sum(dispatched_not_billed), count(*) from order_xref"
    assert c.execute(q).fetchone() == w.execute(q).fetchone()
    assert db.read(c, "select count(*) n from fact_inventory_daily")["n"][0] == db.read(w, "select count(*) n from fact_inventory_daily")["n"][0]
    # sales see every channel; orders count each website order once and each channel's reported orders
    s = sales.summary(c, "2026-11-01", "2026-11-23")
    site = c.execute("""select count(distinct order_ref) from fact_order_line where recognized and channel = 'website'
                        and order_date between '2026-11-01' and '2026-11-23'""").fetchone()[0]
    chan = c.execute("""select sum(channel_orders) from fact_order_line where recognized
                        and order_date between '2026-11-01' and '2026-11-23'""").fetchone()[0]
    assert s["orders"] == site + chan


def test_last_years_history_covers_every_channel(multi, world):
    h = lambda conn: conn.execute("select sum(sales_ex_gst) from fact_category_history").fetchone()[0]
    assert h(multi["conn"]) > 5 * h(world["conn"])


def test_pnl_adds_up(multi):
    c, cl = multi["conn"], load_client()
    st = pnl.statement(c, "2026-08-01", "2026-10-31", "month", cl)
    t = st["Total"]
    assert abs(t["Gross margin"] - (t["Net revenue"] + t["COGS"])) < 1
    assert abs(t["Contribution margin 1"] - (t["Gross margin"] + t["Channel commission and fees"] + t["Shipping and fulfilment"]
                                             + t["Payment gateway and COD"] + t["Packaging"])) < 1
    assert abs(t["EBITDA"] - (t["Contribution margin 2"] + t["Fixed costs"])) < 1
    assert abs(st[["2026-08", "2026-09", "2026-10"]].sum(axis=1) - t).max() < 5          # months add up to the total
    fixed = c.execute("select sum(amount) from fact_opex where month between '2026-08' and '2026-10'").fetchone()[0]
    assert abs(-t["Fixed costs"] - fixed) < 1
    ads = c.execute("select sum(spend) from fact_ad_spend where date between '2026-08-01' and '2026-10-31'").fetchone()[0]
    assert abs(-t["Marketing"] - ads) < 1
    net = c.execute("select sum(net_revenue) from fact_order_line where order_date between '2026-08-01' and '2026-10-31'").fetchone()[0]
    assert abs(t["Net revenue"] - net) < 1
    by_ch = pnl.statement(c, "2026-08-01", "2026-10-31", "channel", cl)
    assert "EBITDA" not in by_ch.dropna(subset=["Website"]).index                          # fixed costs are not split
    assert abs(by_ch.drop(columns=["Total", "% of net revenue"]).sum(axis=1)["Contribution margin 2"]
               - by_ch.loc["Contribution margin 2", "Total"]) < 5
    # Amazon commission at the client's rate
    ce = pnl.components(c, "2026-08-01", "2026-10-31", cl)
    a = ce[ce["channel"] == "amazon"].sum(numeric_only=True)
    assert abs(a["commission"] - (0.14 * a["net_before"] + 25 * a["orders"])) < 1


def test_rates_come_from_the_client_setup():
    from types import SimpleNamespace
    r = pnl.rates(SimpleNamespace(pnl={"channels": {"amazon": {"commission_pct": 9}, "meesho": {"commission_pct": 5}}}))
    assert r["amazon"]["commission_pct"] == 9 and r["amazon"]["fee_per_order"] == 25 and r["meesho"]["commission_pct"] == 5
    assert pnl.rates(None)["website"]["shipping_per_order"] == 65


def test_website_only_data_stops_the_pnl_at_cm1(world):
    st = pnl.statement(world["conn"], "2026-10-01", "2026-10-31", "month", load_client())
    assert "Contribution margin 1" in st.index and "Marketing" not in st.index and "EBITDA" not in st.index


def test_planted_flipkart_overspend_is_found(multi):
    from retail_intel.findings import run_all_findings
    f = [x for x in run_all_findings(multi["conn"]) if x["type"] == "channel_margin"]
    assert [x["id"].split(":")[1] for x in f] == ["flipkart"]
    assert f[0]["est_impact_inr"] > 0 and "Flipkart loses money" in f[0]["title"]
    ev = f[0]["evidence"]
    assert ev["roas"] < ev["roas_before"]


def test_customers_and_funnel(multi):
    c = multi["conn"]
    m = customers.monthly(c)
    assert (m["new_customers"] + m["returning_customers"] == m["active_customers"]).all()
    assert m["orders"].sum() == c.execute("""select count(distinct order_ref) from fact_order_line
                                             where recognized and channel = 'website' and customer_id <> ''""").fetchone()[0]
    s = customers.summary(c, "2026-10-27", "2026-11-23")
    assert 0 < s["repeat_order_pct"] < 100 and s["new_customers"] + s["returning_customers"] == s["customers"]
    co = customers.cohorts(c)
    assert co["month_1_pct"].notna().sum() >= 9 and pd.isna(co.iloc[-1]["month_1_pct"])
    f = customers.funnel_monthly(c)
    assert (f["sessions"] > f["orders"]).all() and f["conversion_pct"].between(0.5, 5).all()


def test_realistic_customers_come_back_like_real_ones(tmp_path):
    """The demo's returning customers are mostly recent buyers: about 1 in 10 new customers orders again the next
    month, and the rate holds steady across cohorts instead of fading as the customer list grows."""
    src, truth, dbp = tmp_path / "s", tmp_path / "t", tmp_path / "d.db"
    generate(src, truth, SynthConfig(realistic_customers=True, target_orders=15000))
    assert run_pipeline(src, dbp, overrides_path=None)["status"] == "ok"
    co = customers.cohorts(db.connect(dbp))
    m1 = co["month_1_pct"].dropna()
    assert 6 < m1.median() < 18 and m1.iloc[-3:].mean() > 0.6 * m1.iloc[:3].mean()


def test_extension_adds_channel_days(multi, tmp_path):
    from retail_intel.synth.extend_days import extend
    src, truth = tmp_path / "src", tmp_path / "truth"
    shutil.copytree(multi["src"], src)
    shutil.copytree(multi["truth_dir"], truth)
    out = extend(src, truth)
    assert out["added_days"] == 6 and out["channel_lines"] > 0
    b = pd.read_csv(src / "billing/billing_invoices.csv", dtype=str, keep_default_na=False)
    late = b[b["invoice_ts"].str[:10] == "2026-11-29"]
    assert set(late["channel"]) >= {"website", "amazon", "nykaa"} or set(late["channel"].replace("", "website")) >= {"website", "amazon"}
    ads = pd.read_csv(src / "marketing/ad_spend_daily.csv")
    assert ads["date"].max() == "2026-11-29"
    assert run_pipeline(src, tmp_path / "e.db", overrides_path=None)["status"] == "ok"


def test_reset_clears_work_but_keeps_people(multi, tmp_path):
    from retail_intel.platform import access, demo_reset, issues, scheduler
    from retail_intel.platform.catalog import active_agents
    dbp = tmp_path / "r.db"
    shutil.copy(multi["db"], dbp)
    conn = db.connect(dbp)
    cl = load_client()
    ag = active_agents(cl)
    access.ensure(conn)
    access.add_member(conn, "asha@example.com", "manager", "Asha", by="test")
    scheduler.run_routine(conn, cl, ag, "manual", "test")
    assert len(issues.list_issues(conn, ag))
    cleared = []

    class FakeStore:
        def clear(self, tables):
            cleared.extend(tables)

    n = demo_reset.clear_state(conn, FakeStore())
    assert n > 0 and "issue_state" in cleared and "members" not in cleared
    li = issues.list_issues(conn, ag)
    assert (li["status"] == "open").all() and li["last_action"].fillna("").eq("").all()   # nothing acted on any more
    scheduler.run_routine(conn, cl, ag, "manual", "test")              # the reset then runs the agents once
    assert "paid_not_dispatched:all" in set(issues.list_issues(conn, ag)["key"])   # finding issues come back too
    assert "asha@example.com" in set(access.members(conn)["email"])
    assert demo_reset.is_current_scale(multi["src"]) and not demo_reset.is_current_scale(tmp_path / "nothing")


def test_business_page_and_finance_desks_run(multi, world, tmp_path):
    from tests.test_app_pages import run_cases
    from retail_intel.platform import scheduler
    from retail_intel.platform.catalog import active_agents
    dbp = tmp_path / "app.db"
    shutil.copy(multi["db"], dbp)
    conn = db.connect(dbp)
    scheduler.run_routine(conn, load_client(), active_agents(load_client()), "manual", "test")
    conn.close()
    cases = [dict(state={"_test_page": "Business"}),
             dict(state={"_test_page": "Business", "pl_by": "Month", "biz_period": "Last 12 months"}),
             dict(state={"_test_page": "Role dashboards", "dash_agent": "revenue_assurance"}),
             dict(state={"_test_page": "Role dashboards", "dash_agent": "chief_of_staff"}),
             dict(state={"_test_page": "Issues", "issue": "channel_margin:flipkart"}),
             dict(state={"_test_page": "Agents and data"}),
             dict(state={"_test_page": "Business"}, press=["sc_save"]),            # the KPI editor saves (all ticked)
             dict(state={"_test_page": "Business", "biz_period": "Last full month"})]
    out = run_cases(dbp, cases)
    for c, o in zip(cases, out):
        assert o["res"] == "ran", (c, o["res"])
    md = out[0]["md"]
    assert "ri-tile" in md and "EBITDA, % of net revenue" in md and "vs previous" in md        # the tiles on top
    for g in ("**Sales**", "**Profit (P&L)**", "**Channels**", "**Customers**", "**Website**", "**Operations**", "**Right now**"):
        assert g in md, g                                                                       # every KPI group
    assert "Reset demo" in out[5]["buttons"]
    # website-only data: the page still opens, with no profit-after-marketing rows
    w = tmp_path / "w.db"
    shutil.copy(world["db_path"], w)
    o = run_cases(w, [dict(state={"_test_page": "Business"})])[0]
    assert o["res"] == "ran" and "EBITDA, % of net revenue" not in o["md"] and "**Sales**" in o["md"]


def test_scorecard_periods_values_and_choices(multi, tmp_path):
    from retail_intel.metrics import scorecard as sc
    p = sc.periods("2026-11-29")
    assert p["Last full month"] == ("2026-10-01", "2026-10-31", "2026-09-01", "2026-09-30")
    assert p["Month to date"] == ("2026-11-01", "2026-11-29", "2026-10-01", "2026-10-29")
    assert p["Last 28 days"] == ("2026-11-02", "2026-11-29", "2026-10-05", "2026-11-01")
    assert p["Last 3 full months"] == ("2026-08-01", "2026-10-31", "2026-05-01", "2026-07-31")
    c, cl = multi["conn"], load_client()
    df = sc.compute(c, "2026-11-23", "Last full month", client=cl).set_index("name")
    assert set(df["group"]) == set(sc.GROUPS)
    oct_net = c.execute("select sum(net_revenue) from fact_order_line where order_date between '2026-10-01' and '2026-10-31'").fetchone()[0]
    sep_net = c.execute("select sum(net_revenue) from fact_order_line where order_date between '2026-09-01' and '2026-09-30'").fetchone()[0]
    r = df.loc["net_revenue"]
    assert abs(r["value"] - oct_net) < 1 and abs(r["previous"] - sep_net) < 1
    assert abs(r["change_value"] - 100 * (oct_net - sep_net) / sep_net) < 1e-6
    assert r["tone"] == ("good" if oct_net > sep_net else "bad")
    assert df.loc["discount_pct", "change"].endswith("pts")                                     # percentages in points
    assert df.loc["paid_not_dispatched", "previous_period"] == "now"
    shares = df[df.index.str.startswith("share_")]["value"].sum()
    assert abs(shares - 100) < 0.01                                                              # channel shares add up
    first = sc.compute(c, "2026-11-23", "Last 12 months", client=cl)
    assert (first.loc[first["kind"] == "period", "previous_period"] == "–").all()               # no year before: no compare
    # each person's own list and tiles
    dbp = tmp_path / "s.db"
    shutil.copy(multi["db"], dbp)
    k = db.connect(dbp)
    assert sc.get_choice(k, "a@x.in")["tiles"] == sc.DEFAULT_TILES and len(sc.get_choice(k)["rows"]) == len(sc.catalogue())
    got = sc.set_choice(k, ["net_revenue", "nope", "ebitda"], ["ebitda"], "a@x.in")
    assert got == {"rows": ["net_revenue", "ebitda"], "tiles": ["ebitda"]}
    assert len(sc.get_choice(k, "b@x.in")["rows"]) == len(sc.catalogue())                     # others keep theirs
    with pytest.raises(ValueError):
        sc.set_choice(k, ["net_revenue"], sc.DEFAULT_TILES + ["orders"], "a@x.in")
    assert sc.set_choice(k, None, user="a@x.in")["tiles"] == sc.DEFAULT_TILES


def test_today_shows_ebitda_and_it_opens_the_pnl(multi, tmp_path):
    from retail_intel.platform import home
    from retail_intel.platform.catalog import active_agents
    dbp = tmp_path / "t.db"
    shutil.copy(multi["db"], dbp)
    conn = db.connect(dbp)
    t = {x["name"]: x for x in home.tiles(conn, active_agents(load_client()))}
    assert "ebitda_pct_28d" in t and t["ebitda_pct_28d"]["page"] == "Business"
    assert t["ebitda_pct_28d"]["text"].endswith("%") and t["ebitda_pct_28d"]["tone"] in ("good", "bad")


# ------------------------------------------------------------------ trust: data health, agreed KPIs, decide this week
@pytest.fixture(scope="module")
def ext(multi, tmp_path_factory):
    """The multi-channel world six days later (Flipkart's settlement arrives two days late), agents run once."""
    from retail_intel.platform import scheduler
    from retail_intel.platform.catalog import active_agents
    from retail_intel.synth.extend_days import extend
    root = tmp_path_factory.mktemp("ext2")
    src, truth, dbp = root / "src", root / "truth", root / "e.db"
    shutil.copytree(multi["src"], src)
    shutil.copytree(multi["truth_dir"], truth)
    shutil.copy(multi["db"], dbp)                    # keeps the column memory of the first load
    out = extend(src, truth)
    assert run_pipeline(src, dbp, overrides_path=None)["status"] == "ok"
    conn = db.connect(dbp)
    cl = load_client()
    ag = active_agents(cl)
    scheduler.run_routine(conn, cl, ag, "manual", "test")
    yield dict(conn=conn, agents=ag, client=cl, out=out, db=dbp)
    conn.close()


def test_data_health_flags_the_late_flipkart_feed(ext):
    from retail_intel.agent.memory import long_term_context
    from retail_intel.platform import data_health as dh
    h = dh.latest(ext["conn"]).set_index("feed")
    assert h.loc["Flipkart settlement", "status"] == dh.LATE and h.loc["Flipkart settlement", "days_behind"] == 2
    assert h.loc["Flipkart settlement", "data_through"] == "2026-11-27"
    for f in ("Website sales (billing)", "Amazon settlement", "Refunds", "Warehouse stock counts"):
        assert h.loc[f, "status"] == dh.OK, f                                   # refunds keep arriving on new days
    w = dh.warnings(ext["conn"])
    assert w == ["Flipkart settlement is 2 days behind (data through 2026-11-27): recent totals leave it out."]
    assert "DATA HEALTH" in long_term_context(ext["conn"]) and w[0] in long_term_context(ext["conn"])
    assert ext["out"]["refunds_added"] > 0


def test_data_health_catches_partial_files_renamed_columns_and_missing_sources(ext, world, tmp_path):
    from retail_intel.platform import data_health as dh
    dbp = tmp_path / "h.db"
    shutil.copy(ext["db"], dbp)
    c = db.connect(dbp)
    last = c.execute("select max(date) from raw_web_daily_items").fetchone()[0]
    c.execute("delete from raw_web_daily_items where date = ? and rowid % 4 <> 0", (last,))   # 3/4 of the day lost
    c.execute('alter table raw_web_sessions rename column sessions to session_count')
    h = dh.check(c).set_index("feed")
    assert h.loc["Website analytics: product views", "status"] == dh.THIN
    assert h.loc["Website analytics: sessions", "status"] == dh.CHANGED
    assert "added: session_count" in h.loc["Website analytics: sessions", "note"]
    assert "removed: sessions" in h.loc["Website analytics: sessions", "note"]
    w = dh.check(world["conn"], remember_columns=False).set_index("feed")       # website-only data
    assert w.loc["Ad spend", "status"] == dh.MISSING and "CM2" in w.loc["Ad spend", "note"]
    assert "Amazon settlement" not in w.index and w.loc["Website sales (billing)", "status"] == dh.OK


def test_every_kpi_has_a_definition_an_owner_and_can_be_signed_off(ext, tmp_path, monkeypatch):
    from retail_intel.metrics import scorecard as sc
    from retail_intel.platform import definitions as d
    cat = sc.catalogue()
    assert all(m.definition and m.owner for m in cat)
    dbp = tmp_path / "d.db"
    shutil.copy(ext["db"], dbp)
    c = db.connect(dbp)
    reg = d.register(c)
    k = reg[reg["kind"] == "kpi"]
    assert len(k) == len(cat) and (k["signed_off"] == "not signed off").all()
    n = d.sign_off_many(c, list(k.loc[k["group"] == "Profit (P&L)", "name"]), "cfo@brand.in")
    appr = d.kpi_approvals(c)
    assert n == sum(m.group == "Profit (P&L)" for m in cat)
    assert appr["ebitda"].startswith("cfo@brand.in on ") and appr["net_revenue"] == ""
    # changing a definition voids its sign-off until it is agreed again
    monkeypatch.setitem(sc.DEFINITIONS, "ebitda", "CM2 minus fixed costs, before one-off items.")
    assert d.kpi_approvals(c)["ebitda"] == ""
    assert "definition changed since" in d.register(c).set_index("key").loc["ebitda", "signed_off"]


def test_decide_this_week_ranks_by_profit_with_cash_and_reasons(ext):
    from retail_intel.platform import decide, issues
    d = decide.this_week(ext["conn"], ext["agents"], 0)
    assert len(d) == (issues.list_issues(ext["conn"], ext["agents"])["status"] == "open").sum()
    sized = d.dropna(subset=["profit"])
    assert list(sized["profit"]) == sorted(sized["profit"], reverse=True)
    assert d["how"].str.len().gt(20).all() and list(d["rank"]) == list(range(1, len(d) + 1))
    gm = decide._gm(ext["conn"])
    row = d.set_index("type")
    li = issues.list_issues(ext["conn"], ext["agents"]).set_index("key")
    v = li.loc["paid_not_dispatched:all", "impact_inr"]
    assert abs(row.loc["paid_not_dispatched", "profit"] - v * decide.CANCEL_SHARE * gm) <= 1
    assert abs(row.loc["paid_not_dispatched", "cash"] - v * decide.CANCEL_SHARE) <= 1
    assert "assume 30%" in row.loc["paid_not_dispatched", "how"]
    if "channel_margin" in row.index:
        loss = li.loc["channel_margin:flipkart", "impact_inr"]
        assert abs(row.loc["channel_margin", "profit"] - loss * 30 / 28) <= 1
    if "low_stock" in row.index and "stockout" in row.index:
        assert row.loc["low_stock"]["cash"] <= 0                                 # buying stock uses cash
    d5 = decide.this_week(ext["conn"], ext["agents"])
    assert len(d5) == min(5, len(d))


def test_trust_screens_run(ext, tmp_path):
    from tests.test_app_pages import run_cases
    dbp = tmp_path / "ui.db"
    shutil.copy(ext["db"], dbp)
    cases = [dict(state={"_test_page": "Today"}),
             dict(state={"_test_page": "Business", "sc_defs": True}),
             dict(state={"_test_page": "Agents and data", "def_kind": "KPIs"}),
             dict(state={"_test_page": "Agents and data", "def_kind": "KPIs", "so_grp": "Sales"}, press=["so_grp_btn"]),
             dict(state={"_test_page": "Issues", "issue": "paid_not_dispatched:all"})]
    out = run_cases(dbp, cases)
    for c, o in zip(cases, out):
        assert o["res"] == "ran", (c, o["res"])
    today = out[0]
    assert "Data health" in today["md"] and "Flipkart settlement" in today["md"]               # the banner
    assert "profit**]" in today["md"] and any(b.startswith(("Get the", "Restock", "Cut ", "Place the", "Invoice"))
                                              for b in today["buttons"])                     # ranked decisions
    assert "KPIs:" in out[2]["md"] and "definitions agreed" in out[2]["md"]


def test_stockout_advice_checks_what_is_already_on_order(world, ext):
    """Before telling anyone to 'order', the agents look at the open purchase orders: on time -> ask for it sooner,
    late -> chase the vendor, too small -> add to it, none -> order today (or a production run for an own plant)."""
    from retail_intel.metrics.replenishment import supply_status
    from retail_intel.platform import decide
    fw = supply_status(world["conn"], "8901000104729", 30.0, "2026-11-23")          # the planted late face wash PO
    assert fw["has_po"] and fw["po_no"] == "PO-2611-001" and fw["days_late"] == 5 and fw["vendor"]
    assert fw["covers_days"] == round(fw["open_qty"] / 30.0, 1)
    assert not supply_status(world["conn"], "no-such-sku", 5.0, "2026-11-23")["has_po"]
    d = decide.this_week(ext["conn"], ext["agents"], 0)
    for _, r in d[d["type"] == "stockout"].iterrows():
        sku = r["key"].split(":", 1)[1]
        s = supply_status(ext["conn"], sku, 1.0)
        if s["has_po"]:
            assert s["po_no"] in r["decision"] and s["vendor"] in r["how"] and s["promised"] in r["how"]
            assert ("Chase" in r["decision"]) == (s["days_late"] > 0)
        else:
            assert "nothing is on order" in r["decision"]
    ev = {f["id"].split(":")[1]: f for f in __import__("retail_intel.findings", fromlist=["x"]).run_all_findings(world["conn"])
          if f["type"] == "stockout" and f["evidence"].get("ongoing")}
    if "8901000104729" in ev:
        assert "PO-2611-001" in ev["8901000104729"]["question"] and "Chase" in ev["8901000104729"]["action"]
