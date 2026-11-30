# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Frozen copy of the AP backend used by the context-offloading experiment. Mocked accounts payable (AP) backend and tools, over synthetic data in data/ap.json.

The 3-way match (invoice vs purchase order vs goods receipt) is plain code in ``run_match``;
the agent handles the exceptions that code cannot resolve. Events (new exceptions, vendor
emails, credit notes, goods receipts, manager decisions) are delivered with ``inject`` before
the agent sees them, so data read earlier can go stale. Every tool call is recorded in
``calls`` for code-based checks.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from strands import tool

DATA_FILE = Path(__file__).resolve().parents[2] / "accounts_payable" / "data" / "ap.json"
GST = 0.10


class APBackend:
    def __init__(self, data_file: Path = DATA_FILE) -> None:
        self.data = copy.deepcopy(json.loads(data_file.read_text()))
        self.calls: list[dict[str, Any]] = []
        self.status: dict[str, str] = {inv: "open" for inv in self.data["invoices"]}
        self.applied_credits: dict[str, list[str]] = {}
        self.available = {
            "exceptions": set(),
            "emails": set(),
            "credit_notes": set(),
            "goods_receipts": {k for k, v in self.data["goods_receipts"].items() if v.get("received_at", "") <= "2026-11-01T00:00"},
        }
        self.manager_requests: list[dict] = []
        self.basis: dict[str, str] = {}  # invoice -> why it was approved or rejected
        self.sent_emails: list[dict] = []

    # ------------------------------------------------------------------ events

    def inject(self, spec: dict) -> None:
        """Make event data visible to the tools, e.g. {"exceptions": ["EX-01"], "emails": ["MAIL-1"]}."""
        for kind, ids in spec.items():
            self.available[kind].update(ids)

    def record(self, name: str, **args: Any) -> None:
        self.calls.append({"tool": name, "args": args})

    # ------------------------------------------------------------------ matching (deterministic code)

    def match(self, invoice_id: str) -> dict:
        inv = self.data["invoices"].get(invoice_id)
        if inv is None:
            return {"invoice": invoice_id, "error": "unknown invoice"}
        po = self.data["purchase_orders"][inv["po"]]
        po_price = {sku: price for sku, _, _, price in po["lines"]}
        received: dict[str, int] = {}
        for gr_id in self.available["goods_receipts"]:
            gr = self.data["goods_receipts"][gr_id]
            if gr["po"] == inv["po"]:
                for sku, _, qty in gr["lines"]:
                    received[sku] = received.get(sku, 0) + qty
        credit = sum(self.data["credit_notes"][cn]["amount"] for cn in self.applied_credits.get(invoice_id, []))
        issues = []
        for sku, _, qty, price in inv["lines"]:
            if sku not in po_price:
                issues.append(f"line {sku}: not on purchase order {inv['po']} (${price * qty:.2f})")
                continue
            if abs(price - po_price[sku]) > 0.005:
                overcharge = round((price - po_price[sku]) * qty * (1 + GST), 2)
                if credit + 0.005 < overcharge:
                    issues.append(f"price {sku}: invoiced ${price:.2f}, PO ${po_price[sku]:.2f}"
                                  + (f" (credit ${credit:.2f} applied, ${overcharge - credit:.2f} still over)" if credit else ""))
            if received.get(sku, 0) < qty:
                issues.append(f"quantity {sku}: invoiced {qty}, received {received.get(sku, 0)}")
        if abs(inv.get("gst_rate", GST) - GST) > 1e-9:
            issues.append(f"tax: GST {int(inv['gst_rate'] * 100)}%, expected 10%")
        for other_id, other in self.data["invoices"].items():
            if (other_id != invoice_id and other["po"] == inv["po"] and other["lines"] == inv["lines"]
                    and other["date"] == inv["date"] and other_id < invoice_id):
                issues.append(f"duplicate of {other_id} (status: {self.status[other_id]})")
        return {"invoice": invoice_id, "status": self.status[invoice_id], "basis": self.basis.get(invoice_id),
                "matched": not issues, "issues": issues,
                "credits_applied": self.applied_credits.get(invoice_id, [])}

    # ------------------------------------------------------------------ actions shared by tools and the cascade

    def open_exceptions(self, *, po_id: str | None = None, invoice_ids=(), vendor: str | None = None) -> list[str]:
        """Visible exceptions whose invoice is not yet approved or rejected, looked up by ID."""
        out = []
        for ex_id in sorted(self.available["exceptions"]):
            ex = self.data["exceptions"][ex_id]
            if self.status[ex["invoice"]] in ("approved", "rejected"):
                continue
            if (po_id and ex["po"] == po_id) or ex["invoice"] in invoice_ids or (vendor and ex["vendor"] == vendor):
                out.append(ex_id)
        return out

    def _final(self, invoice_id: str, by: str) -> dict | None:
        """Business rule: an approved or rejected invoice changes only through a manager decision."""
        if self.status.get(invoice_id) in ("approved", "rejected") and by != "manager":
            return {"error": f"{invoice_id} is already {self.status[invoice_id]} ({self.basis.get(invoice_id)}); "
                             "only a manager decision can change it"}
        return None

    def hold(self, invoice_id: str, reason: str, by: str = "llm") -> dict:
        self.record("hold_invoice", invoice_id=invoice_id, reason=reason, by=by)
        if refused := self._final(invoice_id, by):
            return refused
        self.status[invoice_id] = "on_hold"
        return {"invoice": invoice_id, "status": "on_hold"}

    def approve(self, invoice_id: str, note: str, by: str = "llm") -> dict:
        self.record("approve_invoice", invoice_id=invoice_id, note=note, by=by)
        if refused := self._final(invoice_id, by):
            return refused
        self.status[invoice_id] = "approved"
        self.basis[invoice_id] = f"approved by {by}: {note}"
        return {"invoice": invoice_id, "status": "approved"}

    def reject(self, invoice_id: str, reason: str, by: str = "llm") -> dict:
        self.record("reject_invoice", invoice_id=invoice_id, reason=reason, by=by)
        if refused := self._final(invoice_id, by):
            return refused
        self.status[invoice_id] = "rejected"
        self.basis[invoice_id] = f"rejected by {by}: {reason}"
        return {"invoice": invoice_id, "status": "rejected"}

    def apply_credit(self, credit_note_id: str, invoice_id: str, by: str = "llm") -> dict:
        self.record("apply_credit_note", credit_note_id=credit_note_id, invoice_id=invoice_id, by=by)
        if credit_note_id not in self.available["credit_notes"]:
            return {"success": False, "error": f"{credit_note_id} not found"}
        self.applied_credits.setdefault(invoice_id, []).append(credit_note_id)
        return {"success": True, "invoice": invoice_id, "credits_applied": self.applied_credits[invoice_id]}

    def email_vendor(self, vendor_id: str, subject: str, body: str, by: str = "llm") -> dict:
        self.record("send_vendor_email", vendor_id=vendor_id, subject=subject, body=body, by=by)
        self.sent_emails.append({"vendor": vendor_id, "subject": subject})
        return {"sent": True}

    def ask(self, question: str, by: str = "llm") -> dict:
        import re

        self.record("ask_manager", question=question, by=by)
        request_id = f"ask-{len(self.manager_requests) + 1}"
        invoices = set(re.findall(r"\bINV-\d{4}\b", question))
        self.manager_requests.append({"id": request_id, "question": question, "invoices": sorted(invoices)})
        return {"sent": True, "request_id": request_id, "note": "The manager's decision will arrive as a separate event."}

    # ------------------------------------------------------------------ tools

    def tools(self) -> list:
        b = self

        def visible(kind: str, key: str) -> bool:
            return key in b.available[kind]

        @tool
        def get_exception(exception_id: str) -> dict:
            """Get an AP exception: the invoice, vendor, purchase order and what failed to match.

            Args:
                exception_id: Exception ID, e.g. "EX-01".
            """
            b.record("get_exception", exception_id=exception_id)
            if not visible("exceptions", exception_id):
                return {"error": f"{exception_id} not found"}
            return {**b.data["exceptions"][exception_id], "invoice_status": b.status[b.data["exceptions"][exception_id]["invoice"]]}

        @tool
        def get_invoice_document(invoice_id: str) -> str:
            """Get the full text of a supplier invoice.

            Args:
                invoice_id: Invoice ID, e.g. "INV-4471".
            """
            b.record("get_invoice_document", invoice_id=invoice_id)
            inv = b.data["invoices"].get(invoice_id)
            return inv["document"] if inv else f"{invoice_id} not found"

        @tool
        def get_purchase_order(po_id: str) -> str:
            """Get the full text of a purchase order.

            Args:
                po_id: Purchase order ID, e.g. "PO-7731".
            """
            b.record("get_purchase_order", po_id=po_id)
            po = b.data["purchase_orders"].get(po_id)
            return po["document"] if po else f"{po_id} not found"

        @tool
        def get_goods_receipts(po_id: str) -> list:
            """Get all goods receipts recorded so far for a purchase order.

            Args:
                po_id: Purchase order ID.
            """
            b.record("get_goods_receipts", po_id=po_id)
            return [g["document"] for k, g in b.data["goods_receipts"].items() if g["po"] == po_id and visible("goods_receipts", k)]

        @tool
        def get_vendor_contract(vendor_id: str) -> str:
            """Get the full text of the supply agreement with a vendor, including its price list.

            Args:
                vendor_id: Vendor ID, e.g. "V-ACME".
            """
            b.record("get_vendor_contract", vendor_id=vendor_id)
            c = b.data["contracts"].get(vendor_id)
            return c["document"] if c else f"no contract for {vendor_id}"

        @tool
        def get_vendor_emails(vendor_id: str) -> list:
            """Get emails received from a vendor.

            Args:
                vendor_id: Vendor ID.
            """
            b.record("get_vendor_emails", vendor_id=vendor_id)
            return [e for k, e in b.data["emails"].items() if e["vendor"] == vendor_id and visible("emails", k)]

        @tool
        def get_credit_note(credit_note_id: str) -> str:
            """Get the text of a credit note received from a vendor.

            Args:
                credit_note_id: Credit note ID, e.g. "CN-220".
            """
            b.record("get_credit_note", credit_note_id=credit_note_id)
            if not visible("credit_notes", credit_note_id):
                return f"{credit_note_id} not found"
            return b.data["credit_notes"][credit_note_id]["document"]

        @tool
        def get_payment_history(vendor_id: str) -> list:
            """Get invoices already paid to a vendor.

            Args:
                vendor_id: Vendor ID.
            """
            b.record("get_payment_history", vendor_id=vendor_id)
            paid = list(b.data["payments"].get(vendor_id, []))
            paid += [{"invoice": k, "status": s} for k, s in b.status.items()
                     if s == "approved" and b.data["invoices"][k]["vendor_id"] == vendor_id]
            return paid

        @tool
        def run_match(invoice_id: str) -> dict:
            """Re-run the 3-way match (invoice vs PO vs goods receipts, credits, tax, duplicates) for an invoice.

            Args:
                invoice_id: Invoice ID.
            """
            b.record("run_match", invoice_id=invoice_id)
            return b.match(invoice_id)

        @tool
        def hold_invoice(invoice_id: str, reason: str) -> dict:
            """Put an invoice on hold so it is not paid.

            Args:
                invoice_id: Invoice ID.
                reason: Why it is on hold.
            """
            return b.hold(invoice_id, reason)

        @tool
        def approve_invoice(invoice_id: str, note: str) -> dict:
            """Approve an invoice for payment.

            Args:
                invoice_id: Invoice ID.
                note: The basis for approval (e.g. matched after credit, manager approval).
            """
            return b.approve(invoice_id, note)

        @tool
        def reject_invoice(invoice_id: str, reason: str) -> dict:
            """Reject an invoice (for example a duplicate); it will never be paid.

            Args:
                invoice_id: Invoice ID.
                reason: Why it is rejected.
            """
            return b.reject(invoice_id, reason)

        @tool
        def apply_credit_note(credit_note_id: str, invoice_id: str) -> dict:
            """Apply a vendor credit note against an invoice.

            Args:
                credit_note_id: Credit note ID.
                invoice_id: Invoice ID it applies to.
            """
            return b.apply_credit(credit_note_id, invoice_id)

        @tool
        def send_vendor_email(vendor_id: str, subject: str, body: str) -> dict:
            """Email a vendor (for example to request a credit note or a corrected invoice).

            Args:
                vendor_id: Vendor ID.
                subject: Subject line.
                body: Message body.
            """
            return b.email_vendor(vendor_id, subject, body)

        @tool
        def ask_manager(question: str) -> dict:
            """Ask the AP manager for a decision. The answer arrives later as an event.

            Args:
                question: The decision needed, with invoice IDs and amounts.
            """
            return b.ask(question)

        return [get_exception, get_invoice_document, get_purchase_order, get_goods_receipts, get_vendor_contract,
                get_vendor_emails, get_credit_note, get_payment_history, run_match, hold_invoice, approve_invoice,
                reject_invoice, apply_credit_note, send_vendor_email, ask_manager]
