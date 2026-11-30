"""Lessons: how the agents learn from corrections in the conversation itself, without a new build.

Nobody "trains" anything. Two things happen in the chat (Ask an agent, or asking an agent on an issue):

  1. The owner pushes back ("did you check the PO?", "that's wrong, Dermalab is our contract manufacturer").
     The agent checks again with its tools and answers properly; then the exchange is read once more (a cheap model
     call) and, if it taught something, one LESSON is saved: a short rule or fact.
  2. The agent notices a gap by itself (its own earlier answer, or a standard check that missed something) and ends
     its answer with "Lesson: ...". That line is saved the same way.

Every later answer starts with the active lessons for that agent, so the same question comes out right next time.

Each lesson has a SCOPE:
    client    a fact about this business (suppliers, calendars, preferences): stays in this client's memory
    product   a gap in the product's logic that every client would hit ("check open POs before saying order"):
              used straight away here AND queued for the common build (Agents and data -> Learning -> build list);
              once a build handles it, it is marked built and leaves the prompt (the code now does it)
"""
from __future__ import annotations

import json
import re
from datetime import datetime

import pandas as pd

from .. import db

TABLE = "agent_lessons"
MAX_IN_PROMPT = 15
KINDS = ("fact", "rule", "missing_check", "missing_data")
BUILD = ("new", "in_build", "built", "not_needed")
CORRECTION = re.compile(
    r"\b(wrong|incorrect|not (right|correct|true)|you missed|missed|didn'?t|did not|did you (check|see|consider|look)|"
    r"forgot|should (have|be|check|consider)|also (check|consider|look)|actually|that'?s not|isn'?t right|instead|"
    r"why (didn'?t|not)|no[,.]|you need to|always|never|remember that|note that|keep in mind|gap)\b", re.I)
LESSON_LINE = re.compile(r"^\s*(?:\*\*)?\s*(lesson|gap noted)\s*(?:\*\*)?\s*:\s*(.+)$", re.I | re.M)
JUDGE = """You read one exchange between a business owner and an AI analyst agent for a D2C beauty brand.
Decide whether the owner's message corrects the agent or teaches it something it should always do or know.
Reply with JSON only, no prose:
{"lesson": true|false,
 "text": "one short instruction or fact the agent should apply from now on, in plain words (empty if none)",
 "scope": "client" if it is a fact or preference about THIS business (a supplier, a person, a calendar, a policy),
          "product" if it is a gap in how the analysis is done that any brand would hit (a check to run, data to look at),
 "kind": "fact" | "rule" | "missing_check" | "missing_data"}
A plain follow-up question, thanks, or a new topic is not a lesson."""


def ensure(conn) -> None:
    conn.execute(f"""create table if not exists {TABLE} (id integer, created_at text, agent text, scope text, kind text,
                     lesson text, trigger text, source text, session_id text, active integer, uses integer,
                     build_status text, note text)""")


def _norm(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (t or "").lower()) if len(w) > 2}


def _similar(a: str, b: str) -> bool:
    x, y = _norm(a), _norm(b)
    return bool(x and y) and len(x & y) / len(x | y) >= 0.6


def add(conn, agent: str, lesson: str, scope: str = "product", kind: str = "rule", trigger: str = "",
        source: str = "owner correction", session_id: str = "") -> dict | None:
    """Save one lesson (or count it again when the same lesson is already there). Returns the saved row."""
    lesson = re.sub(r"\s+", " ", (lesson or "").strip().strip('"'))[:400]
    if len(lesson) < 8:
        return None
    ensure(conn)
    scope = scope if scope in ("client", "product") else "product"
    kind = kind if kind in KINDS else "rule"
    rows = db.read(conn, f"select id, lesson from {TABLE} where active = 1")
    for _, r in rows.iterrows():
        if _similar(r["lesson"], lesson):
            conn.execute(f"update {TABLE} set uses = uses + 1 where id = ?", (int(r["id"]),))
            conn.commit()
            return dict(id=int(r["id"]), lesson=r["lesson"], repeated=True)
    nid = (conn.execute(f"select coalesce(max(id), 0) + 1 from {TABLE}").fetchone()[0])
    conn.execute(f"insert into {TABLE} values (?,?,?,?,?,?,?,?,?,1,0,?,'')",
                 (nid, datetime.now().isoformat(timespec="seconds"), agent or "all", scope, kind, lesson,
                  (trigger or "")[:600], source, session_id or "", "new" if scope == "product" else "not_needed"))
    conn.commit()
    return dict(id=nid, lesson=lesson, scope=scope, kind=kind, source=source, repeated=False)


def _judge(model, question: str, prev_answer: str, answer: str) -> dict:
    text, _ = model.complete(JUDGE, f"Agent's earlier answer:\n{(prev_answer or '')[:1500]}\n\nOwner's message:\n"
                                    f"{question}\n\nAgent's new answer:\n{(answer or '')[:1500]}")
    m = re.search(r"\{.*\}", text or "", re.S)
    return json.loads(m.group(0)) if m else {}


def capture(conn, agent: str, session_id: str, question: str, prev_answer: str, answer: str, model=None) -> list[dict]:
    """After an answer: save what it taught. Lines the agent marked 'Lesson:' are always saved (it caught a gap
    itself); an owner message that reads like a correction is judged by the model (or, with no model, saved as said)."""
    out = []
    for _, text in LESSON_LINE.findall(answer or ""):
        r = add(conn, agent, text, "product", "missing_check", question, "self-caught", session_id)
        if r:
            out.append(r)
    if prev_answer and CORRECTION.search(question or ""):
        j = {}
        if model is not None:
            try:
                j = _judge(model, question, prev_answer, answer)
            except Exception:
                j = {}
            if j and j.get("lesson") and j.get("text"):
                r = add(conn, agent, j["text"], j.get("scope", "product"), j.get("kind", "rule"), question,
                        "owner correction", session_id)
                if r and not any(x["id"] == r["id"] for x in out):
                    out.append(r)
        elif not out:                                    # no model to judge: keep the owner's own words
            r = add(conn, agent, question, "product", "rule", question, "owner correction", session_id)
            if r:
                out.append(r)
    return out


def strip_lesson_lines(answer: str) -> str:
    """The answer as shown: the 'Lesson:' line is shown separately as 'Learned'."""
    return LESSON_LINE.sub("", answer or "").rstrip()


def active(conn, agent: str | None = None) -> pd.DataFrame:
    if not db.table_exists(conn, TABLE):
        return pd.DataFrame(columns=["id", "agent", "scope", "kind", "lesson", "uses"])
    # every agent applies every lesson: facts are about the business, rules are about doing the analysis right
    df = db.read(conn, f"select * from {TABLE} where active = 1 and build_status <> 'built'")
    return df.sort_values(["uses", "id"], ascending=[False, False])


def for_prompt(conn, agent: str | None = None) -> str:
    """The lessons an agent must apply, for its instructions."""
    df = active(conn, agent).head(MAX_IN_PROMPT)
    if df.empty:
        return ""
    lines = [f"- {r['lesson']}" + (" (about this business)" if r["scope"] == "client" else "") for _, r in df.iterrows()]
    return ("\n\nLESSONS FROM EARLIER CORRECTIONS - apply these every time; they override your defaults:\n"
            + "\n".join(lines))


def all_lessons(conn) -> pd.DataFrame:
    ensure(conn)
    return db.read(conn, f"select * from {TABLE} order by id desc")


def update(conn, lesson_id: int, **fields) -> None:
    ensure(conn)
    for k, v in fields.items():
        if k in ("active", "build_status", "scope", "note"):
            conn.execute(f"update {TABLE} set {k} = ? where id = ?", (v, int(lesson_id)))
    conn.commit()


def build_queue_markdown(conn, client_name: str = "") -> str:
    """The product gaps to bring into the common build (every client gets them), for the next build session."""
    df = all_lessons(conn)
    q = df[(df["scope"] == "product") & df["build_status"].isin(["new", "in_build"])]
    head = f"# Build queue from agent lessons{' - ' + client_name if client_name else ''}\n\n" \
           f"{len(q)} product gaps learned in conversations, most repeated first. Build each into the common code " \
           "(with a test), then mark it built in Agents and data -> Learning.\n"
    rows = [f"\n## {i}. {r['lesson']}\n- Kind: {r['kind']} · source: {r['source']} · agent: {r['agent']} · "
            f"repeated {int(r['uses'])} times · first seen {r['created_at'][:10]}\n- What the owner said: {r['trigger']}"
            for i, (_, r) in enumerate(q.sort_values(["uses", "id"], ascending=[False, True]).iterrows(), 1)]
    return head + "".join(rows)
