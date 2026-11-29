"""How agents know each other and work together.

Every agent is told, automatically, who else is on the team: each colleague's role, the decisions it owns, the
number it is judged on, and the actions it can take. Nothing is wired by hand: the cards are generated from the
agent files, so a new agent is known to all the others the moment its file is added.

Agents then have four ways to work together (all on the same engine):
  ask_agent       consult a colleague and wait for its answer (one level deep; the colleague uses its own tools)
  hand_over       pass work to a colleague as a case in its inbox (internal, so allowed at any autonomy level)
  update_case     accept, finish or return a case handed to you
  propose_action  prepare something that leaves the company (email, PO file, vendor note); it waits for approval

This mirrors how agent systems are built in practice: a shared registry of agent cards (what each one can do),
agent-as-tool consultation for questions, and a shared task object for work that changes hands. Hand-overs are
recorded, so the owner sees who passed what to whom and what became of it.
"""
from __future__ import annotations

from .registry import ACTIONS, KPIS, load_plugins


def agent_card(t) -> str:
    load_plugins()
    judged = KPIS.get(t.north_star).label if t.north_star in KPIS else (t.north_star or "-")
    acts = ", ".join(ACTIONS.get(a).label.lower() for a in getattr(t, "actions", []) if a in ACTIONS) or "none"
    return (f"- {t.name} (id: {t.id}), {t.role}. Owns: {'; '.join(t.decisions) or '-'}. Judged on: {judged}. "
            f"Can prepare: {acts}.")


def team_text(team: list, me) -> str:
    others = [t for t in team if t.id != getattr(me, "id", None)]
    if not others:
        return ""
    return ("\nYOUR TEAM (other agents; consult them with ask_agent, or pass work with hand_over when it is theirs to do)\n"
            + "\n".join(agent_card(t) for t in others) +
            "\nHand over only work another agent owns, with a clear request. Do not hand back and forth.\n")


def meta_tool_schemas(team: list, me, depth: int) -> list[dict]:
    """Collaboration tools offered to an agent. A consulted agent (depth 1) cannot consult again."""
    load_plugins()
    others = [t.id for t in team if t.id != getattr(me, "id", None)]
    out = []
    if others and depth == 0:
        out.append(dict(name="ask_agent", description="Ask another agent a question and get its answer, based on its "
                        "own data and tools. Use when the answer needs a colleague's area.",
                        input_schema=dict(type="object", required=["agent", "question"], properties=dict(
                            agent={"type": "string", "enum": others}, question={"type": "string"}))))
    if others:
        out.append(dict(name="hand_over", description="Pass work another agent owns to its inbox as a case: a title, "
                        "what you found, what you ask it to do, and optionally a named work list of the items.",
                        input_schema=dict(type="object", required=["agent", "title", "requested"], properties=dict(
                            agent={"type": "string", "enum": others}, title={"type": "string"},
                            summary={"type": "string"}, requested={"type": "string"},
                            worklist={"type": "string", "description": "optional: stuck_orders, unbilled_shipments, "
                                      "open_complaints, complaints_on_stuck_orders, overdue_pos, reorder_at_risk"}))))
    out.append(dict(name="update_case", description="Accept, finish or return a case another agent handed to you.",
                    input_schema=dict(type="object", required=["case_id", "status"], properties=dict(
                        case_id={"type": "integer"}, status={"type": "string", "enum": ["accepted", "done", "returned"]},
                        note={"type": "string"}))))
    acts = [a for a in getattr(me, "actions", []) if a in ACTIONS]
    if acts:
        props = dict(action={"type": "string", "enum": acts}, case_id={"type": "integer"})
        for a in acts:
            for k, v in ACTIONS.get(a).params.items():
                props.setdefault(k, v)
        desc = "; ".join(f"{a}: {ACTIONS.get(a).description}" for a in acts)
        out.append(dict(name="propose_action", description="Prepare an action for the owner to approve (nothing is sent "
                        "until approved). Recipients must be directory entries such as people:cx_lead or vendor:V01. "
                        + desc, input_schema=dict(type="object", required=["action"], properties=props)))
    return out


META_TOOLS = ("ask_agent", "hand_over", "update_case", "propose_action")
