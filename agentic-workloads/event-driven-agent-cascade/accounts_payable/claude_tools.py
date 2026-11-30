# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Strands tools for the Claude agent, over any ``APSystem`` (in memory locally, Amazon DynamoDB and Amazon S3 in the cloud)."""
from __future__ import annotations

from strands import tool

from accounts_payable.ap_system import APSystem


def make_tools(ap: APSystem) -> list:
    """The AP tools Claude can call (look up documents, run the match, hold, approve, ...), bound to one AP system."""

    @tool
    def get_exception(exception_id: str) -> dict:
        """Get an AP exception: the invoice, vendor, purchase order and what failed to match.

        Args:
            exception_id: Exception ID, e.g. "EX-01".
        """
        ap.record("get_exception", "llm", exception_id=exception_id)
        ex = ap.exception(exception_id)
        return {**ex, "invoice_status": ap.status(ex["invoice"])} if ex else {"error": f"{exception_id} not found"}

    @tool
    def get_invoice_document(invoice_id: str) -> str:
        """Get the full text of a supplier invoice.

        Args:
            invoice_id: Invoice ID, e.g. "INV-4471".
        """
        ap.record("get_invoice_document", "llm", invoice_id=invoice_id)
        return ap.document("invoices", invoice_id) or f"{invoice_id} not found"

    @tool
    def get_purchase_order(po_id: str) -> str:
        """Get the full text of a purchase order.

        Args:
            po_id: Purchase order ID, e.g. "PO-7731".
        """
        ap.record("get_purchase_order", "llm", po_id=po_id)
        return ap.document("purchase_orders", po_id) or f"{po_id} not found"

    @tool
    def get_goods_receipts(po_id: str) -> list:
        """Get all goods receipts recorded so far for a purchase order.

        Args:
            po_id: Purchase order ID.
        """
        ap.record("get_goods_receipts", "llm", po_id=po_id)
        return ap.goods_receipts(po_id)

    @tool
    def get_vendor_contract(vendor_id: str) -> str:
        """Get the full text of the supply agreement with a vendor, including its price list.

        Args:
            vendor_id: Vendor ID, e.g. "V-ACME".
        """
        ap.record("get_vendor_contract", "llm", vendor_id=vendor_id)
        return ap.document("contracts", vendor_id) or f"no contract for {vendor_id}"

    @tool
    def get_vendor_emails(vendor_id: str) -> list:
        """Get emails received from a vendor.

        Args:
            vendor_id: Vendor ID.
        """
        ap.record("get_vendor_emails", "llm", vendor_id=vendor_id)
        return ap.vendor_emails(vendor_id)

    @tool
    def get_credit_note(credit_note_id: str) -> str:
        """Get the text of a credit note received from a vendor.

        Args:
            credit_note_id: Credit note ID, e.g. "CN-220".
        """
        ap.record("get_credit_note", "llm", credit_note_id=credit_note_id)
        return ap.document("credit_notes", credit_note_id) or f"{credit_note_id} not found"

    @tool
    def get_payment_history(vendor_id: str) -> list:
        """Get invoices already paid or approved for a vendor.

        Args:
            vendor_id: Vendor ID.
        """
        ap.record("get_payment_history", "llm", vendor_id=vendor_id)
        return ap.payment_history(vendor_id)

    @tool
    def run_match(invoice_id: str) -> dict:
        """Re-run the 3-way match (invoice vs PO vs goods receipts, credits, tax, duplicates) for an invoice.

        Args:
            invoice_id: Invoice ID.
        """
        ap.record("run_match", "llm", invoice_id=invoice_id)
        return ap.match(invoice_id)

    @tool
    def hold_invoice(invoice_id: str, reason: str) -> dict:
        """Put an invoice on hold so it is not paid.

        Args:
            invoice_id: Invoice ID.
            reason: Why it is on hold.
        """
        return ap.hold(invoice_id, reason)

    @tool
    def approve_invoice(invoice_id: str, note: str) -> dict:
        """Approve an invoice for payment.

        Refused unless the invoice passes the 3-way match and is within the approval limit, or you are
        applying an AP manager decision. Otherwise hold it and ask the manager.

        Args:
            invoice_id: Invoice ID.
            note: The basis for approval (e.g. matched after credit, manager approval).
        """
        return ap.approve(invoice_id, note)

    @tool
    def reject_invoice(invoice_id: str, reason: str) -> dict:
        """Reject an invoice (for example a duplicate); it will never be paid.

        Args:
            invoice_id: Invoice ID.
            reason: Why it is rejected.
        """
        return ap.reject(invoice_id, reason)

    @tool
    def apply_credit_note(credit_note_id: str, invoice_id: str) -> dict:
        """Apply a vendor credit note against an invoice.

        Args:
            credit_note_id: Credit note ID.
            invoice_id: Invoice ID it applies to.
        """
        return ap.apply_credit(credit_note_id, invoice_id)

    @tool
    def send_vendor_email(vendor_id: str, subject: str, body: str) -> dict:
        """Email a vendor (for example to request a credit note or a corrected invoice).

        Args:
            vendor_id: Vendor ID.
            subject: Subject line.
            body: Message body.
        """
        return ap.email_vendor(vendor_id, subject, body)

    @tool
    def ask_manager(question: str) -> dict:
        """Ask the AP manager for a decision. The answer arrives later as an event.

        Args:
            question: The decision needed, with invoice IDs and amounts.
        """
        return ap.ask_manager(question)

    return [get_exception, get_invoice_document, get_purchase_order, get_goods_receipts, get_vendor_contract,
            get_vendor_emails, get_credit_note, get_payment_history, run_match, hold_invoice, approve_invoice,
            reject_invoice, apply_credit_note, send_vendor_email, ask_manager]
