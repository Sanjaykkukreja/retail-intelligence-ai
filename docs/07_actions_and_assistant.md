# 07 Actions, teamwork and the assistant

Status 29 Nov 2026: actions and agent teamwork BUILT on demo data (see 'As built' below). The assistant with documents is not built yet.

## Actions: a small catalog of generic action types, configured into playbooks

Same pattern as agents: an action type is code (a plug-in, written once). A playbook is configuration that binds a trigger to a configured action.

### Action types (plug-ins)

| Type | What it does | Risk | Default autonomy |
|---|---|---|---|
| notify | Email (later WhatsApp, Slack) to a person or role from the directory | Low | L3 act after approval |
| handoff | Pass items to a department as a tracked task: owner, due date, attached list | Low | L3 |
| create_document | Draft a PO, debit note or journal in the client's system (via connector) or as a file | Medium | L2 draft |
| update_record | Change a status or field in a client system | Medium | L2 |
| message_customers | Templated message to customers (consent, DPDP, WhatsApp template rules) | High | L3, always reviewed, built last |

### Playbook (one per trigger)

```toml
[[playbooks]]
id = "stuck_paid_orders"
agent = "revenue_assurance"
trigger = { finding = "paid_not_dispatched" }   # or { kpi = "...", above = 20 } or { schedule = "daily 09:00" }
action = "handoff"
to = "role:warehouse_lead"                        # from the people/roles directory, never typed by the model
attach = "order_to_cash_gaps.paid_not_dispatched" # Python builds the list (CSV); the model only writes the note
due_days = 2
autonomy = 3
outcome = "kpi:paid_not_dispatched falls"
```

### How an action runs

Trigger fires -> the agent drafts (Claude writes the note; Python attaches the data) -> goes to the approvals inbox, by autonomy level -> the executor sends or creates -> audit log entry -> outcome check feeds the agent's scorecard.

### Safety rules
- Recipients come only from a people/roles directory, never from model text.
- Every action has an idempotency key, so the same thing is never sent twice.
- Dry-run mode per client.
- Rate limits.
- Everything is logged: who approved, what was sent, when.
- Payments and vendor bank changes never go above L3.
- An agent is never judged on a number it can move by acting alone: "stuck orders fell" counts only if refunds and cancellations did not rise (guardrails).

### Depends on
Persistent storage (built: `platform/state.py`) for the action queue, the audit log and the directory. Email needs a sending account (a Gmail app password over SMTP, or a transactional service such as Resend), stored in Secrets.

## The assistant: one more agent on the same engine, not a separate product

- **What it is:** a catch-all assistant that reads across all agents' data and the client's documents: SOPs, vendor contracts and rate cards, policies, past reports.
- **Documents** become a tool, `search_documents`. Files are uploaded, split, embedded and stored (pgvector in Postgres). Answers cite the document and page.
- **Delegation:** the assistant can call specialist agents as tools, instead of telling the owner to go and ask them.
- **Shared tool:** the same document tool helps other agents. For example, the bills matcher checks a vendor bill against the contract's rate card.

## Order
1. Supabase (built 28 Nov; live once the secret is added)
2. Actions v1: notify plus handoff, with an approvals inbox and an audit log
3. Zoho Books connector
4. Assistant with documents and delegation
5. create_document (draft PO)
6. Customer messaging

## As built (29 Nov 2026)

| Piece | Where | What it does |
|---|---|---|
| Action types | `retail_intel/action_types/standard.py` | `email_team`, `handoff_department`, `create_po_file` (to the purchase manager, never the vendor), `vendor_note` |
| Work lists | `retail_intel/worklists/standard.py` | stuck_orders, unbilled_shipments, open_complaints, complaints_on_stuck_orders, overdue_pos, reorder_at_risk, reorder_all |
| Action engine | `platform/action_engine.py` | propose, approve (sends once), reject, event log; outbox unless SMTP_* secrets are set; DEMO_EMAIL_TO redirect; reserved `.example` addresses never sent |
| Cases | `platform/cases.py` | hand-overs between agents with status (open, accepted, done, returned) and history |
| Team | `platform/team.py` | team cards generated from agent files; tools ask_agent (one level), hand_over, update_case, propose_action |
| Playbooks | `catalog/playbooks.toml`, `platform/playbooks.py` | the routine without the AI: proactive (`when`) and reactive (`on_case`) rules; run daily and from the Control tower |
| Directory and inventory policy | `catalog/clients/demo.toml` | who actions may reach; lead time, safety stock, review days, MOQ, case pack per category |

The demo chain the playbooks produce: Customer care finds 9 customers chasing stuck orders -> hands the case to Revenue assurance and drafts a reply brief for the care team -> Revenue assurance accepts and drafts a hand-off to the warehouse (73 orders, due tomorrow). Replenishment drafts a note to each late vendor, hands the out-of-stock face wash to Customer care, which accepts and drafts a reply brief; Replenishment also drafts one PO file per vendor for SKUs that run out before a new order could land.

Email setup (optional): add SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD, SMTP_FROM and DEMO_EMAIL_TO to Streamlit Secrets. With DEMO_EMAIL_TO, every approved email goes to that one inbox, marked [DEMO for <recipient>].
