"""The first four action types. Text is templated by Python; an agent may add a short note, never rows or addresses."""
from __future__ import annotations

from datetime import date, timedelta

from ..metrics.common import as_of as _as_of
from ..metrics.replenishment import po_lines_by_vendor
from ..platform.action_engine import ActionType, Draft, resolve, table_preview, to_csv, worklist_rows
from ..platform.registry import action_type

NOTE_CHARS = 800


def _note(payload) -> str:
    n = (payload.get("message") or "").strip()[:NOTE_CHARS]
    return f"\n\nNote: {n}" if n else ""


SIGN = "\n\n- Sent from Retail Intelligence after approval by the owner."


@action_type
class EmailTeam(ActionType):
    name, label, risk = "email_team", "Email a person or team", "low"
    description = "Email someone in the directory, optionally with a work list attached (e.g. stuck orders)."
    params = {"to": {"type": "string", "description": "directory entry, e.g. people:cx_lead"},
              "subject": {"type": "string"}, "message": {"type": "string"},
              "worklist": {"type": "string", "description": "optional named list to attach"}}

    def draft(self, conn, client, payload) -> Draft:
        key, name, email = resolve(client, payload.get("to", ""))
        body, att, csv, n = f"Hello {name},{_note(payload)}", "", "", 0
        if payload.get("worklist"):
            df, wl = worklist_rows(conn, client, payload["worklist"], payload.get("where"))
            n, att, csv = len(df), f"{payload['worklist']}_{_as_of(conn)}.csv", to_csv(df)
            body += f"\n\n{wl['label']}: {n}\n{table_preview(df)}"
        subject = (payload.get("subject") or "Update from Retail Intelligence")[:150]
        return Draft(key, name, email, subject, body + SIGN, att, csv, n)


@action_type
class HandoffDepartment(ActionType):
    name, label, risk = "handoff_department", "Hand items to a department to act on", "low"
    description = "Send a department a list to work through, with a due date (e.g. warehouse: dispatch stuck orders)."
    params = {"to": {"type": "string"}, "title": {"type": "string"}, "worklist": {"type": "string"},
              "due_days": {"type": "integer"}, "message": {"type": "string"}}

    def draft(self, conn, client, payload) -> Draft:
        key, name, email = resolve(client, payload.get("to", ""))
        df, wl = worklist_rows(conn, client, payload["worklist"], payload.get("where"))
        due = (date.fromisoformat(_as_of(conn)) + timedelta(days=int(payload.get("due_days", 2)))).isoformat()
        title = (payload.get("title") or wl["label"])[:120]
        body = (f"Hello {name},\n\nPlease action the {len(df)} items below by {due} and reply with what was done "
                f"(the full list is attached).{_note(payload)}\n\n{wl['label']}:\n{table_preview(df)}")
        return Draft(key, name, email, f"Action needed by {due}: {title}", body + SIGN,
                     f"{payload['worklist']}_{_as_of(conn)}.csv", to_csv(df), len(df))


@action_type
class CreatePoFile(ActionType):
    name, label, risk = "create_po_file", "Create a draft purchase order file", "medium"
    description = ("Build a draft PO for one vendor from the reorder plan (quantities from the inventory policy) and "
                   "send the file to the purchase manager to release. Never sent to the vendor directly.")
    params = {"vendor_id": {"type": "string"}, "worklist": {"type": "string", "enum": ["reorder_at_risk", "reorder_all"]},
              "message": {"type": "string"}}

    def draft(self, conn, client, payload) -> Draft:
        vid = payload["vendor_id"]
        _, vname, _ = resolve(client, f"vendor:{vid}")
        plan, _ = worklist_rows(conn, client, payload.get("worklist", "reorder_at_risk"))
        lines = po_lines_by_vendor(plan).get(vid)
        if lines is None or lines.empty:
            raise ValueError(f"nothing to reorder from {vid} on this list")
        key, name, email = resolve(client, "people:purchase_manager")
        day = _as_of(conn)
        po = lines.assign(vendor_id=vid, vendor_name=vname, draft_po_date=day)[
            ["draft_po_date", "vendor_id", "vendor_name", "master_sku_id", "name", "order_qty", "unit_cost", "order_value",
             "runs_out_on", "at_risk_before_arrival"]]
        total = float(po["order_value"].sum())
        body = (f"Hello {name},\n\nDraft purchase order for {vname} ({vid}): {len(po)} SKUs, "
                f"{int(po['order_qty'].sum())} units, about Rs {total:,.0f} at cost. Quantities follow the inventory "
                f"policy (lead time, safety stock, review period, MOQ, case pack). Please review and release it in the "
                f"purchase system.{_note(payload)}\n\n{table_preview(po, ['name', 'order_qty', 'order_value', 'runs_out_on'])}")
        return Draft(key, name, email, f"Draft PO for {vname}: {len(po)} SKUs, Rs {total:,.0f}", body + SIGN,
                     f"draft_po_{vid}_{day}.csv", to_csv(po), len(po))


@action_type
class VendorNote(ActionType):
    name, label, risk = "vendor_note", "Ask a vendor about a late purchase order", "low"
    description = "Polite, firm note to the vendor of an overdue PO asking for a dispatch date and tracking."
    params = {"po_no": {"type": "string"}, "message": {"type": "string"}}

    def draft(self, conn, client, payload) -> Draft:
        df, _ = worklist_rows(conn, client, "overdue_pos")
        row = df[df["po_no"] == payload.get("po_no")]
        if row.empty:
            raise ValueError(f"{payload.get('po_no')} is not an overdue purchase order")
        r = row.iloc[0]
        key, name, email = resolve(client, f"vendor:{r['vendor_id']}")
        urgent = " We are out of stock of this item and customers are waiting." if bool(r["out_of_stock_now"]) else ""
        body = (f"Dear {name} team,\n\nOur purchase order {r['po_no']} for {r['name']} ({int(r['open_qty'])} units) was "
                f"promised for {r['promised_date']} and has not reached our warehouse ({int(r['days_late'])} days late)."
                f"{urgent}\n\nPlease reply within 24 hours with the dispatch date and tracking details, or tell us if "
                f"a part shipment is possible.{_note(payload)}\n\nThank you.")
        return Draft(key, name, email, f"PO {r['po_no']} is {int(r['days_late'])} days late: please confirm dispatch",
                     body + SIGN, "", "", 1)


@action_type
class MarkdownOffer(ActionType):
    name, label, risk = "markdown_offer", "Approve a markdown on aged stock", "medium"
    description = ("Propose discounts on aged stock (from the aged-stock list, capped by the margin floor). On approval "
                   "the offers are written to the approved-offers register, so these discounts are not flagged as "
                   "leakage, and the merchandising lead is told to set them live.")
    params = {"days": {"type": "integer", "description": "how long the markdown runs (default 30)"},
              "message": {"type": "string"}}

    def draft(self, conn, client, payload) -> Draft:
        df, _ = worklist_rows(conn, client, "aged_stock_markdowns")
        if df.empty:
            raise ValueError("no aged stock needs a markdown")
        key, name, email = resolve(client, "people:merchandiser")
        days = int(payload.get("days", 30))
        start = _as_of(conn)
        end = (date.fromisoformat(start) + timedelta(days=days)).isoformat()
        offer = df.assign(start=start, end=end)[["master_sku_id", "name", "category", "suggested_discount_pct", "start", "end",
                                                 "days_of_cover", "excess_units", "units_cleared_30d", "cash_released_at_cost",
                                                 "margin_after_discount_pct", "why"]]
        cash = float(offer["cash_released_at_cost"].sum())
        body = (f"Hello {name},\n\nPlease set these markdowns live from {start} to {end}. They clear aged stock (days of "
                f"cover above the category threshold) and every discount keeps gross margin above the floor. Expected "
                f"cash released in 30 days: about Rs {cash:,.0f} at cost (assumes the markdown elasticity in the "
                f"definitions register).{_note(payload)}\n\n"
                f"{table_preview(offer, ['name', 'suggested_discount_pct', 'days_of_cover', 'units_cleared_30d'])}")
        return Draft(key, name, email, f"Markdown {len(offer)} aged SKUs to release about Rs {cash:,.0f}", body + SIGN,
                     f"markdowns_{start}.csv", to_csv(offer), len(offer))

    def on_approve(self, conn, action: dict) -> None:
        """Approval IS the offer: write each line to the register, then refresh fact_offers."""
        import io

        import pandas as pd

        from ..core.build_ops import build_commercial
        rows = pd.read_csv(io.StringIO(action["attachment_csv"]), dtype={"master_sku_id": str})
        for i, r in rows.iterrows():
            conn.execute("""insert into offers_app (offer_id, name, scope, scope_value, max_discount_pct, start, "end",
                            reason, approved_by, approved_on, action_id) values (?,?,?,?,?,?,?,?,?,?,?)""",
                         (f"APP-{action['id']}-{i + 1}", f"Aged-stock markdown: {r['name']}", "sku", r["master_sku_id"],
                          float(r["suggested_discount_pct"]), r["start"], r["end"], "aged_stock",
                          action.get("decided_by") or "owner", r["start"], int(action["id"])))
        conn.commit()
        build_commercial(conn)
