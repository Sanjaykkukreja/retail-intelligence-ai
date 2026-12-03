"""Agents learn from corrections in the conversation, without a build: the owner pushes back (or the agent catches a
gap itself), a lesson is saved, and every later answer by every agent carries it. Product gaps are also queued for
the common build; once built they leave the prompt. Scripted models: no network."""
import json
import shutil

import pytest

from retail_intel import db
from retail_intel.agent import lessons as L
from retail_intel.agent.models import ModelTurn, ScriptedModel, Usage
from retail_intel.agent.orchestrator import Agent
from retail_intel.platform.catalog import load_templates


def say(text):
    return ModelTurn(text, [], Usage())


@pytest.fixture()
def ldb(world, tmp_path):
    p = tmp_path / "l.db"
    shutil.copy(world["db_path"], p)
    return str(p)


def judge(scope="product", text="Before advising to order a product that is out of stock, check its open purchase "
                                "orders: supplier, due date, whether late."):
    return ScriptedModel(lambda c, t: say(json.dumps(dict(lesson=True, text=text, scope=scope, kind="missing_check"))),
                         model="claude-haiku-5-5")


def test_an_owner_correction_in_the_chat_becomes_a_lesson_every_agent_applies(ldb):
    planner = load_templates()["replenishment"]
    def answer(c, t):
        if "Did you check" in c.user_text:
            return say("You are right: the open PO from Dermalab is on time. Ask them to bring it forward.")
        return say("The moisturizer is out of stock: order today.")
    sonnet = ScriptedModel(answer, model="claude-sonnet-5-5")
    a = Agent(ldb, sonnet, router_model=judge(), template=planner)
    r1 = a.ask("What should I do about the moisturizer stockout?")
    assert r1.lessons == []                                                       # a first question teaches nothing
    r2 = a.ask("Did you check the open PO before saying order?", r1.session_id)
    assert len(r2.lessons) == 1 and "open purchase orders" in r2.lessons[0]["lesson"]
    conn = db.connect(ldb)
    row = L.all_lessons(conn).iloc[0]
    assert row["source"] == "owner correction" and row["scope"] == "product" and row["build_status"] == "new"
    # the next question, in a new conversation, to a DIFFERENT agent, starts with the lesson
    cos = load_templates()["chief_of_staff"]
    seen = ScriptedModel(lambda c, t: say("ok"), model="claude-sonnet-5-5")
    Agent(ldb, seen, router_model=judge(), template=cos).ask("Why did haircare sales drop in October?")
    assert "LESSONS FROM EARLIER CORRECTIONS" in seen.conversations[0].system
    assert "open purchase orders" in seen.conversations[0].system
    # the same correction again is counted, not duplicated
    L.add(conn, "replenishment", "Before advising to order a product that is out of stock, check its open purchase orders: "
                                 "supplier, due date, whether late.")
    assert len(L.all_lessons(conn)) == 1 and int(L.all_lessons(conn).iloc[0]["uses"]) == 1


def test_the_agent_catches_a_gap_itself_and_the_line_is_shown_as_learned(ldb):
    text = ("Stock is out; PO-2611-009 is due 12 Dec.\n\nLesson: check the open purchase order and its due date before "
            "recommending a new order.")
    a = Agent(ldb, ScriptedModel(lambda c, t: say(text)), router_model=judge(), template=load_templates()["replenishment"])
    r = a.ask("Why is the moisturizer out of stock?")
    assert [l["source"] for l in r.lessons] == ["self-caught"] and "Lesson:" not in r.answer
    assert "PO-2611-009" in r.answer


def test_plain_follow_ups_teach_nothing_and_client_facts_stay_out_of_the_build(ldb):
    conn = db.connect(ldb)
    assert L.capture(conn, "chief_of_staff", "s", "Thanks, and what about haircare?", "earlier", "answer", judge()) == []
    got = L.capture(conn, "chief_of_staff", "s", "Actually Dermalab is our contract manufacturer, not a trader.",
                    "earlier", "noted", judge("client", "Dermalab is the brand's contract manufacturer."))
    assert got and got[0]["scope"] == "client"
    assert "Dermalab" not in L.build_queue_markdown(conn)                         # a fact about this client
    L.add(conn, "replenishment", "Check open purchase orders before advising a new order.")
    q = L.build_queue_markdown(conn, "GlowBasket")
    assert "Check open purchase orders" in q and "1 product gaps" in q


def test_built_or_forgotten_lessons_leave_the_prompt(ldb):
    conn = db.connect(ldb)
    a = L.add(conn, "replenishment", "Check open purchase orders before advising a new order.")
    b = L.add(conn, "chief_of_staff", "Diwali sale days are never compared with normal days.", scope="client", kind="fact")
    assert "open purchase orders" in L.for_prompt(conn) and "Diwali" in L.for_prompt(conn)
    L.update(conn, a["id"], build_status="built")                                 # the code now does it
    L.update(conn, b["id"], active=0)                                             # wrong: forgotten
    assert L.for_prompt(conn) == ""


def test_without_a_model_the_owner_words_are_kept_and_learning_never_breaks_an_answer(ldb):
    conn = db.connect(ldb)
    got = L.capture(conn, "replenishment", "s", "You missed the open PO; always check purchase orders first.",
                    "order today", "corrected", model=None)
    assert got and "always check purchase orders" in got[0]["lesson"]

    class Broken:
        def complete(self, *a):
            raise RuntimeError("down")
    assert L.capture(conn, "replenishment", "s", "That's wrong, check stock first", "x", "y", Broken()) == []


def test_learning_tab_runs(ldb, world):
    from tests.test_app_pages import run_cases
    conn = db.connect(ldb)
    L.add(conn, "replenishment", "Check open purchase orders before advising a new order.")
    conn.close()
    out = run_cases(ldb, [dict(state={"_test_page": "Agents and data"}),
                          dict(state={"_test_page": "Agents and data", "ls_pick": 1}, press=["ls_built"])])
    assert out[0]["res"] == "ran" and "Mark built" in out[0]["buttons"]
    assert out[1]["res"] in ("ran", "stopped")
    assert db.connect(ldb).execute("select build_status from agent_lessons").fetchone()[0] == "built"


def test_every_agent_has_a_full_constitution():
    """Identity, instructions, examples, fallbacks: in every agent's instructions."""
    from retail_intel.agent.prompts import build_system
    for t in load_templates().values():
        s = build_system(t)
        assert f"You are the {t.name} agent" in s and t.goal in s
        for part in ("HOW TO WORK", "ANSWER FORMAT", "WHEN SOMETHING IS NOT FOUND OR NOT YOURS", "HARD RULES", "EXAMPLES",
                     "outside what you cover", "closest"):
            assert part in s, (t.id, part)
        ex = s[s.index("EXAMPLES"):s.index("WHAT WE ALREADY KNOW")]
        assert "Rs X" in ex and not any(ch.isdigit() and ex[i - 3:i] == "Rs " for i, ch in enumerate(ex))  # no real rupees
