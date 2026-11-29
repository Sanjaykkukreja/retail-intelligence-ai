"""Sign-in and roles, the agent schedule, and the decisions ledger."""
import shutil
from datetime import datetime, timezone

import pytest

from retail_intel import db
from retail_intel.actions import decide, list_recommendations
from retail_intel.platform import access, ledger, scheduler as sc
from retail_intel.platform import action_engine as ae
from retail_intel.platform.catalog import active_agents, load_client
from retail_intel.platform.state import STATE_TABLES

IST = datetime(2026, 11, 29, 6, 40, tzinfo=timezone.utc)          # 12:10 in India


@pytest.fixture()
def conn(world, tmp_path):
    p = tmp_path / "a.db"
    shutil.copy(world["db_path"], p)
    return db.connect(p)


@pytest.fixture(scope="module")
def client():
    return load_client()


# ------------------------------------------------------------------ access
def test_roles_are_permission_bundles():
    assert access.can({"role": "admin"}, "manage_members")
    assert access.can({"role": "approver"}, "approve") and not access.can({"role": "approver"}, "edit_rules")
    assert access.can({"role": "manager"}, "ask") and not access.can({"role": "manager"}, "approve")
    assert not access.can({"role": "viewer"}, "ask") and access.can({"role": "viewer"}, "view")
    assert not access.can(None, "view")
    assert set(access.ROLES["admin"]) == set(access.PERMISSIONS)


def test_only_members_and_listed_admins_get_in(conn, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "Boss@Brand.in")
    assert access.member(conn, "boss@brand.in")["role"] == "admin"
    assert access.member(conn, "stranger@gmail.com") is None
    access.add_member(conn, "Asha@Brand.in", "approver", "Asha", by="boss@brand.in")
    assert access.member(conn, "asha@brand.in")["role"] == "approver"
    access.set_active(conn, "asha@brand.in", False, by="boss@brand.in")
    assert access.member(conn, "asha@brand.in") is None
    with pytest.raises(ValueError):
        access.set_active(conn, "boss@brand.in", False)            # secrets admins cannot be locked out from the app
    with pytest.raises(ValueError):
        access.add_member(conn, "not-an-email", "admin")
    with pytest.raises(ValueError):
        access.add_member(conn, "x@y.in", "superuser")
    assert STATE_TABLES["members"] == "replace"


def test_sign_in_mode_and_password(monkeypatch):
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    assert access.mode(False) == "open" and access.mode(True) == "sso"
    monkeypatch.setenv("APP_PASSWORD", "glow-2026")
    assert access.mode(False) == "password"
    assert access.check_password("glow-2026") and not access.check_password("glow")
    assert access.shared_user()["role"] == "approver"


def test_decisions_record_who_decided(conn, client):
    rec = list_recommendations(conn, "proposed").iloc[0]
    decide(conn, int(rec["id"]), True, "ok", by="asha@brand.in")
    assert conn.execute("select decided_by from recommendations where id=?", (int(rec["id"]),)).fetchone()[0] == "asha@brand.in"


# ------------------------------------------------------------------ schedule
def test_schedule_times_and_every_hours():
    s = sc.clean(dict(mode="times", times=["19:30", "07:30", "13:30"]))
    assert s["times"] == ["07:30", "13:30", "19:30"]
    assert sc.last_slot(s, IST).strftime("%H:%M") == "07:30" and sc.next_slot(s, IST).strftime("%H:%M") == "13:30"
    e = sc.clean(dict(mode="every", every_hours=3, window_start="08:00", window_end="20:00", days=["mon", "fri"]))
    assert [t.strftime("%H:%M") for t in sc.times_of_day(e)] == ["08:00", "11:00", "14:00", "17:00", "20:00"]
    assert sc.next_slot(e, IST).strftime("%a %H:%M") == "Mon 08:00"             # 29 Nov 2026 is a Sunday
    for bad in (dict(mode="times", times=[]), dict(times=["7.30pm"]), dict(mode="every", every_hours=0),
                dict(window_start="20:00", window_end="08:00")):
        with pytest.raises(ValueError):
            sc.clean(bad)


def test_tick_runs_once_per_missed_time_and_respects_off(conn, client):
    agents = active_agents(client)
    sc.save(conn, dict(mode="times", times=["07:30", "13:30"]))
    first = sc.tick(conn, client, agents, "test", IST)
    assert first is not None and first["new_items"] > 0
    assert sc.tick(conn, client, agents, "test", IST) is None                       # already ran for 07:30
    later = datetime(2026, 11, 29, 8, 5, tzinfo=timezone.utc)                       # 13:35 IST
    assert sc.tick(conn, client, agents, "test", later) is not None
    assert len(sc.runs(conn)) == 2
    sc.save(conn, dict(enabled=False, mode="times", times=["07:30"]))
    assert sc.tick(conn, client, agents, "test", datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)) is None
    assert STATE_TABLES["routine_runs"] == "append"


# ------------------------------------------------------------------ decisions ledger
def test_ledger_records_expected_effect_and_review_date(conn, client):
    agents = active_agents(client)
    a = ae.propose(conn, client, "margin_control", "markdown_offer", {"days": 30})
    ae.approve(conn, a["id"], "asha@brand.in", mailer=ae.Mailer())
    rec = list_recommendations(conn, "proposed")
    rec = rec[rec["type"] == "stockout"].iloc[0] if (rec["type"] == "stockout").any() else rec.iloc[0]
    decide(conn, int(rec["id"]), True, by="asha@brand.in")
    r = ledger.review(conn).set_index("source")
    md = r.loc["action"]
    assert md["kpi"] == "aged_stock_value" and md["expected_inr"] > 0 and "cash" in md["expected_text"]
    assert md["review_on"] > md["data_as_of"]
    assert set(r["status"]) == {"waiting for new data"}                            # demo data does not move
    s = ledger.summary(conn, 7)
    assert s["approved"] == 2 and s["expected_inr"] > 0
    ledger.record(conn, client, "action", ae.get(conn, a["id"]))                     # recording twice changes nothing
    assert len(ledger.review(conn)) == 2


def test_ledger_judges_against_the_baseline(conn, client):
    ledger.ensure(conn)
    conn.execute("insert into decisions_ledger values ('t:1','rec',1,'replenishment','test','2026-11-01T00:00:00',"
                 "'2026-11-01','stockout_lost_sales','Lost','down',99999999,1000,'x','2026-11-10')")
    conn.commit()
    row = ledger.review(conn).set_index("key").loc["t:1"]
    assert row["status"] == "improved"                                               # now far below the baseline


# ------------------------------------------------------------------ own accounts (email + password)
def test_accounts_mode_needs_admin_email_and_password(monkeypatch):
    monkeypatch.delenv("APP_PASSWORD", raising=False)
    monkeypatch.setenv("ADMIN_EMAILS", "boss@brand.in")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    assert access.mode(False) == "open"
    monkeypatch.setenv("ADMIN_PASSWORD", "Admin-pass-123")
    assert access.mode(False) == "accounts" and access.mode(True) == "sso"


def test_admin_adds_a_person_who_sets_their_own_password(conn, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "boss@brand.in")
    monkeypatch.setenv("ADMIN_PASSWORD", "Admin-pass-123")
    admin, _ = access.sign_in(conn, "Boss@Brand.in", "Admin-pass-123")
    assert admin["role"] == "admin"
    access.add_member(conn, "asha@brand.in", "approver", "Asha", by="boss@brand.in")
    first = access.first_password()
    access.set_password(conn, "asha@brand.in", first, must_change=True)
    u, _ = access.sign_in(conn, "asha@brand.in", first)
    assert u["must_change"] and u["role"] == "approver"
    with pytest.raises(ValueError):
        access.set_password(conn, "asha@brand.in", "short")
    access.set_password(conn, "asha@brand.in", "Better-pass-42")
    assert access.sign_in(conn, "asha@brand.in", first)[0] is None
    u, _ = access.sign_in(conn, "asha@brand.in", "Better-pass-42")
    assert u and not u["must_change"]
    stored = conn.execute("select pw_hash from members where email='asha@brand.in'").fetchone()[0]
    assert stored.startswith("pbkdf2_sha256$") and "Better" not in stored               # only a salted hash is kept
    assert access.sign_in(conn, "nobody@brand.in", "x")[0] is None


def test_wrong_passwords_lock_the_account(conn):
    access.add_member(conn, "ravi@brand.in", "manager")
    access.set_password(conn, "ravi@brand.in", "Good-pass-123")
    t0 = datetime(2026, 11, 29, 10, 0)
    for _ in range(access.MAX_TRIES):
        assert access.sign_in(conn, "ravi@brand.in", "wrong", now=t0)[0] is None
    user, why = access.sign_in(conn, "ravi@brand.in", "Good-pass-123", now=t0)
    assert user is None and "Try again in" in why                                     # right password, still locked
    assert access.sign_in(conn, "ravi@brand.in", "Good-pass-123", now=datetime(2026, 11, 29, 10, 16))[0]


def test_remembered_browser_and_how_it_is_revoked(conn):
    from datetime import timedelta
    access.add_member(conn, "asha@brand.in", "approver")
    access.set_password(conn, "asha@brand.in", "Better-pass-42")
    tok = access.start_session(conn, "asha@brand.in")
    assert access.session_user(conn, tok)["email"] == "asha@brand.in"
    assert conn.execute("select count(*) from login_sessions where token_hash = ?", (tok,)).fetchone()[0] == 0  # hash only
    assert access.session_user(conn, tok, now=datetime.now() + timedelta(days=31)) is None      # expires
    assert access.session_user(conn, "made-up-token") is None
    access.end_session(conn, tok)                                                                # sign out
    assert access.session_user(conn, tok) is None
    tok = access.start_session(conn, "asha@brand.in")
    access.set_password(conn, "asha@brand.in", "Another-pass-77")                              # reset = signed out
    assert access.session_user(conn, tok) is None
    tok = access.start_session(conn, "asha@brand.in")
    access.set_active(conn, "asha@brand.in", False)                                             # removed = signed out
    assert access.session_user(conn, tok) is None
    assert STATE_TABLES["login_sessions"] == "replace"


def test_email_directory_edits_reach_the_agents(conn, client):
    from retail_intel.platform import directory
    import copy
    c2 = copy.deepcopy(client)
    with pytest.raises(ValueError):
        directory.save(conn, c2, "people", "warehouse_lead", "Ramesh", "not-an-email")
    directory.save(conn, c2, "people", "warehouse_lead", "Ramesh (warehouse)", "ramesh@glowbasket.in")
    directory.save(conn, c2, "vendor", "V01", "", "orders@vendor-one.in")
    assert ae.resolve(c2, "people:warehouse_lead") == ("people:warehouse_lead", "Ramesh (warehouse)", "ramesh@glowbasket.in")
    assert ae.resolve(c2, "vendor:V01")[2] == "orders@vendor-one.in"
    c3 = copy.deepcopy(client)
    directory.apply(conn, c3)                                                    # what the scheduler and app do at start
    assert ae.resolve(c3, "people:warehouse_lead")[2] == "ramesh@glowbasket.in"
    assert STATE_TABLES["directory_entries"] == "replace"
