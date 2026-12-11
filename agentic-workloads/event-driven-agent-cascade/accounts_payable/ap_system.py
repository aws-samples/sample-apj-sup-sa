# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The accounts payable (AP) system the cascade and the Claude agent work against.

``APSystem`` holds the business logic (3-way match, business rules, activity log) over two kinds of data:

* **reference data**, seeded once and read-only: vendors, contracts, purchase orders, goods receipts,
  invoices, emails, credit notes. Every record has ``received_at``; reads return only records received
  up to the run's clock, so an agent cannot see Tuesday's email on Monday.
* **run state**, keyed by ``run_id``: invoice statuses, credits applied, manager requests, the clock,
  and the activity log (every action by code, Strands Decider or Claude). A new test run is a new run_id.

Storage is pluggable: ``InMemoryAPSystem`` (local) and ``DynamoAPSystem`` (cloud, in ap_system_dynamodb.py)
implement the same small set of storage primitives. A real deployment would implement ``APSystem``
against its ERP instead.
"""
from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

DATA_FILE = Path(__file__).resolve().parent / "data" / "ap.json"
POLICY_FILE = Path(__file__).resolve().parents[1] / "cascade" / "routing_policy.yaml"
GST = 0.10
MANAGER_HOLD = "held by manager"  # prefix of the basis recorded when a manager decides to hold an invoice


def approval_limit() -> float:
    """Invoices above this total need a manager decision; the same limit the router uses (routing_policy.yaml)."""
    import yaml

    return float(yaml.safe_load(POLICY_FILE.read_text())["auto_approve_max_total"])
WEEK_START = datetime(2026, 11, 2)  # "Mon" in the event stream
_DAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4}


def to_iso(at: str) -> str:
    """'Mon 09:00' -> '2026-11-02T09:00'; ISO strings pass through."""
    if re.match(r"^\d{4}-\d{2}-\d{2}T", at):
        return at
    day, hhmm = at.split()
    hour, minute = map(int, hhmm.split(":"))
    return (WEEK_START + timedelta(days=_DAYS[day], hours=hour, minutes=minute)).strftime("%Y-%m-%dT%H:%M")


def load_reference(path: Path = DATA_FILE) -> dict:
    """Load the seeded reference data from data/ap.json."""
    return json.loads(path.read_text())


class APSystem(ABC):
    """The AP system: business logic over pluggable storage (see the module docstring)."""
    def __init__(self, reference: dict, run_id: str) -> None:
        self.ref = reference
        self.run_id = run_id

    # ------------------------------------------------------------------ storage primitives

    @abstractmethod
    def _get(self, key: str) -> Any:
        """Read one run-state value by key (None if missing)."""

    @abstractmethod
    def _put(self, key: str, value: Any) -> None:
        """Write one run-state value by key."""

    @abstractmethod
    def _append(self, kind: str, item: dict) -> int:
        """Append to a per-run list (activity, calls, requests); returns its sequence number."""

    @abstractmethod
    def _list(self, kind: str, after: int = -1) -> list[dict]:
        """Read a per-run list in order, optionally only the items after sequence number ``after``."""

    # ------------------------------------------------------------------ clock and visibility

    @property
    def now(self) -> str:
        """The run's current time (ISO), set from each event's time."""
        return self._get("clock") or "2026-11-01T00:00"

    def set_clock(self, at: str) -> None:
        """Move the run's clock to an event's time; records received later become invisible."""
        self._put("clock", to_iso(at))

    def _visible(self, record: dict) -> bool:
        """Has this record reached the AP system yet, by the run's clock?"""
        return record.get("received_at", "0000") <= self.now

    def _ref(self, kind: str, key: str) -> dict | None:
        """A reference record (invoice, email, ...) if it exists and has been received."""
        record = self.ref[kind].get(key)
        return record if record is not None and self._visible(record) else None

    # ------------------------------------------------------------------ run state

    def status(self, invoice_id: str) -> str:
        """An invoice's status in this run: open, on_hold, approved or rejected."""
        return self._get(f"status#{invoice_id}") or "open"

    def statuses(self) -> dict[str, str]:
        """Every invoice's status in this run."""
        return {inv: self.status(inv) for inv in self.ref["invoices"]}

    def basis(self, invoice_id: str) -> str | None:
        """Why an invoice was approved or rejected, and by whom (code, manager or Claude)."""
        return self._get(f"basis#{invoice_id}")

    def credits(self, invoice_id: str) -> list[str]:
        """Credit notes applied to an invoice in this run."""
        return self._get(f"credits#{invoice_id}") or []

    def record(self, tool: str, by: str, **args: Any) -> None:
        """Log one action or lookup (tool, who did it, arguments, current event) for the evaluation's checks."""
        self._append("calls", {"tool": tool, "by": by, "args": args, "event": self._get("event")})

    def calls(self) -> list[dict]:
        """Every recorded action in this run, in order."""
        return self._list("calls")

    def begin_event(self, event_id: str, event_type: str | None = None, invoice_ids=()) -> None:
        """Mark which event is being handled, so recorded actions are attributed to it.

        The event type and its invoice IDs matter for one rule: only while a manager decision is handled, and
        only for the invoices that decision names, may an invoice that fails the match, or is above the
        approval limit, be approved (see ``_by_manager``).
        """
        self._put("event", event_id)
        self._put("event_type", event_type)
        self._put("event_invoices", list(invoice_ids))

    # ------------------------------------------------------------------ lookups by ID (code layer)

    def exception(self, exception_id: str) -> dict | None:
        """An exception record by ID, if it has been received."""
        return self._ref("exceptions", exception_id)

    def open_exceptions(self, *, po_id: str | None = None, invoice_ids=()) -> list[str]:
        """Received exceptions whose invoice is not yet approved or rejected, looked up by PO or invoice IDs."""
        out = []
        for ex_id, ex in sorted(self.ref["exceptions"].items()):
            if not self._visible(ex) or self.status(ex["invoice"]) in ("approved", "rejected"):
                continue
            if (po_id and ex["po"] == po_id) or ex["invoice"] in invoice_ids:
                out.append(ex_id)
        return out

    def vendor_of(self, *, invoice_id: str | None = None, email_id: str | None = None) -> str | None:
        """The vendor an invoice or email belongs to."""
        if invoice_id:
            return self.ref["invoices"][invoice_id]["vendor_id"]
        if email_id:
            return self.ref["emails"][email_id]["vendor"]
        return None

    # ------------------------------------------------------------------ deterministic matching

    def match(self, invoice_id: str) -> dict:
        """The 3-way match, in code: compare the invoice with its PO and goods receipts.

        Issues found: lines not on the PO, prices above the PO (unless credits cover the difference),
        quantities not yet received, the wrong GST rate, and an earlier identical invoice (duplicate).
        No issues means "matched".
        """
        inv = self._ref("invoices", invoice_id)
        if inv is None:
            return {"invoice": invoice_id, "error": "unknown invoice"}
        po_price = {sku: price for sku, _, _, price in self.ref["purchase_orders"][inv["po"]]["lines"]}
        received: dict[str, int] = {}
        for gr in self.ref["goods_receipts"].values():
            if gr["po"] == inv["po"] and self._visible(gr):
                for sku, _, qty in gr["lines"]:
                    received[sku] = received.get(sku, 0) + qty
        credit = sum(self.ref["credit_notes"][cn]["amount"] for cn in self.credits(invoice_id))
        issues = []
        priced: list[tuple[str, float, float, int]] = []  # (sku, invoiced price, PO price, qty) above the PO
        for sku, _, qty, price in inv["lines"]:
            if sku not in po_price:
                issues.append(f"line {sku}: not on purchase order {inv['po']} (${price * qty:.2f})")
                continue
            if price > po_price[sku] + 0.005:  # only overcharges: a cheaper line must not offset a dearer one
                priced.append((sku, price, po_price[sku], qty))
            if received.get(sku, 0) < qty:
                issues.append(f"quantity {sku}: invoiced {qty}, received {received.get(sku, 0)}")
        # Credits are checked against the total price overcharge, so one credit cannot cover several lines.
        total_over = round(sum((price - po) * qty * (1 + GST) for _, price, po, qty in priced), 2)
        if credit + 0.005 < total_over:
            for sku, price, po, _ in priced:
                issues.append(f"price {sku}: invoiced ${price:.2f}, PO ${po:.2f}"
                              + (f" (credit ${credit:.2f} applied, ${total_over - credit:.2f} still over in total)" if credit else ""))
        if abs(inv.get("gst_rate", GST) - GST) > 1e-9:
            issues.append(f"tax: GST {int(inv['gst_rate'] * 100)}%, expected 10%")
        for other_id, other in self.ref["invoices"].items():
            if (other_id < invoice_id and self._visible(other) and other["po"] == inv["po"]
                    and other["lines"] == inv["lines"] and other["date"] == inv["date"]):
                issues.append(f"duplicate of {other_id} (status: {self.status(other_id)})")
        return {"invoice": invoice_id, "status": self.status(invoice_id), "basis": self.basis(invoice_id),
                "matched": not issues, "issues": issues, "credits_applied": self.credits(invoice_id)}

    def overcharge(self, invoice_id: str) -> float:
        """How much the invoice charges above the PO, including GST (lines not on the PO count in full)."""
        inv = self.ref["invoices"][invoice_id]
        po = {sku: price for sku, _, _, price in self.ref["purchase_orders"][inv["po"]]["lines"]}
        return round(sum(max(0.0, price - po.get(sku, 0.0)) * qty for sku, _, qty, price in inv["lines"]) * (1 + GST), 2)

    # ------------------------------------------------------------------ actions (shared by code and Claude)

    def _by_manager(self, invoice_id: str, by: str) -> bool:
        """Is this action the manager's decision on this invoice?

        True for the manager themselves, or for code or Claude applying a manager decision event, but only
        for the invoices that event names: a decision about INV-4471 does not cover any other invoice.
        """
        if by == "manager":
            return True
        return (self._get("event_type") == "manager_decision"
                and invoice_id in (self._get("event_invoices") or []))

    def _final(self, invoice_id: str, by: str) -> dict | None:
        """Business rule: an approved or rejected invoice changes only through a manager decision."""
        if self.status(invoice_id) in ("approved", "rejected") and by != "manager":
            return {"error": f"{invoice_id} is already {self.status(invoice_id)} ({self.basis(invoice_id)}); "
                             "only a manager decision can change it"}
        return None

    def hold(self, invoice_id: str, reason: str, by: str = "llm") -> dict:
        """Put an invoice on hold (refused if it is already final, see ``_final``).

        A manager's hold is recorded, with the manager's words, as the invoice's basis. From then on only a
        manager decision can approve it (see ``_needs_manager``); a later match only prompts a release request.
        """
        self.record("hold_invoice", by, invoice_id=invoice_id, reason=reason)
        if refused := self._final(invoice_id, by):
            return refused
        self._put(f"status#{invoice_id}", "on_hold")
        if self._by_manager(invoice_id, by):  # the manager, or code or Claude applying their decision
            self._put(f"basis#{invoice_id}", f"{MANAGER_HOLD}: {reason}")
            self._put(f"release_asked#{invoice_id}", False)
        return {"invoice": invoice_id, "status": "on_hold"}

    def manager_hold(self, invoice_id: str) -> bool:
        """Has a manager decided to hold this invoice (and not approved or rejected it since)?"""
        return (self.basis(invoice_id) or "").startswith(MANAGER_HOLD)

    def request_release(self, invoice_id: str, question: str, by: str = "code") -> dict | None:
        """Ask the AP manager to release a held invoice, once per hold; None if already asked.

        Holds are often conditional ("until a credit note arrives") and the condition may be something no
        event reports (an inspection, a legal review), so no layer decides it is met: the manager does.
        """
        if self._get(f"release_asked#{invoice_id}"):
            return None
        self._put(f"release_asked#{invoice_id}", True)
        return self.ask_manager(question, by=by)

    def _needs_manager(self, invoice_id: str, by: str) -> dict | None:
        """Business rule: without a manager decision, approve only a matched invoice within the approval limit.

        Applies to code and to Claude alike, and a manager's hold (``manager_hold``) can be lifted only by a
        manager decision. Claude may approve such an invoice only while it handles a manager decision event
        that names it (``_by_manager``), which is how the manager's approval reaches it. An invoice the AP
        system has not received is never approved.
        """
        if self._ref("invoices", invoice_id) is None:
            return {"error": f"{invoice_id} cannot be approved: the AP system has not received it"}
        if self._by_manager(invoice_id, by):
            return None
        result = self.match(invoice_id)
        if "error" in result:
            return {"error": f"{invoice_id} cannot be approved: {result['error']}"}
        total = self.ref["invoices"][invoice_id]["total"]
        reasons = list(result.get("issues", [])) if not result.get("matched") else []
        if total > approval_limit():
            reasons.append(f"total ${total:,.2f} is above the ${approval_limit():,.2f} approval limit")
        if self.manager_hold(invoice_id):
            reasons.append(f"the AP manager decided to hold it ({self.basis(invoice_id)})")
        if reasons:
            return {"error": f"{invoice_id} cannot be approved without a manager decision: " + "; ".join(reasons)
                             + ". Hold it, and ask the AP manager (ask_manager) if it should be paid."}
        return None

    def approve(self, invoice_id: str, note: str, by: str = "llm") -> dict:
        """Approve an invoice for payment and record why (refused if final, or if it needs a manager decision)."""
        self.record("approve_invoice", by, invoice_id=invoice_id, note=note)
        if refused := self._final(invoice_id, by) or self._needs_manager(invoice_id, by):
            return refused
        self._put(f"status#{invoice_id}", "approved")
        self._put(f"basis#{invoice_id}", f"approved by {by}: {note}")
        return {"invoice": invoice_id, "status": "approved"}

    def reject(self, invoice_id: str, reason: str, by: str = "llm") -> dict:
        """Reject an invoice (e.g. a duplicate or a superseded one) and record why."""
        self.record("reject_invoice", by, invoice_id=invoice_id, reason=reason)
        if refused := self._final(invoice_id, by):
            return refused
        self._put(f"status#{invoice_id}", "rejected")
        self._put(f"basis#{invoice_id}", f"rejected by {by}: {reason}")
        return {"invoice": invoice_id, "status": "rejected"}

    def apply_credit(self, credit_note_id: str, invoice_id: str, by: str = "llm") -> dict:
        """Apply a received credit note to an invoice; the next match takes it into account."""
        self.record("apply_credit_note", by, credit_note_id=credit_note_id, invoice_id=invoice_id)
        note = self._ref("credit_notes", credit_note_id)
        if note is None:
            return {"success": False, "error": f"{credit_note_id} not found"}
        if note.get("for_invoice") != invoice_id:
            return {"success": False, "error": f"{credit_note_id} is for {note.get('for_invoice')}, not {invoice_id}"}
        if credit_note_id in self.credits(invoice_id):
            return {"success": False, "error": f"{credit_note_id} is already applied to {invoice_id}"}
        credits = self.credits(invoice_id) + [credit_note_id]
        self._put(f"credits#{invoice_id}", credits)
        return {"success": True, "invoice": invoice_id, "credits_applied": credits}

    def email_vendor(self, vendor_id: str, subject: str, body: str, by: str = "llm") -> dict:
        """Send an email to a vendor (recorded only: this mock sends nothing)."""
        self.record("send_vendor_email", by, vendor_id=vendor_id, subject=subject, body=body)
        return {"sent": True}

    def ask_manager(self, question: str, by: str = "llm") -> dict:
        """Ask the AP manager for a decision; the answer arrives later as a manager_decision event."""
        self.record("ask_manager", by, question=question)
        invoices = sorted(set(re.findall(r"\bINV-\d{4}\b", question)))
        seq = self._append("requests", {"question": question, "invoices": invoices})
        return {"sent": True, "request_id": f"ask-{seq + 1}", "note": "The manager's decision will arrive as a separate event."}

    # ------------------------------------------------------------------ activity log

    def log_activity(self, outcome: dict) -> int:
        """Append one event's routing outcome (layer, answer, actions, reply) to the activity log."""
        return self._append("activity", outcome)

    def activity(self, after: int = -1) -> list[dict]:
        """The activity log, optionally only entries after sequence number ``after``."""
        return self._list("activity", after)

    def log_llm_usage(self, usage: dict) -> int:
        """Token usage of one Claude escalation (cloud mode, where Claude runs in another process)."""
        return self._append("llm_usage", usage)

    def llm_usage(self) -> list[dict]:
        """Token usage of every Claude escalation in this run (cloud mode)."""
        return self._list("llm_usage")

    def last_escalation(self) -> int:
        """Sequence number of the last event sent to Claude (-1 if none): the start of the next digest."""
        value = self._get("last_escalation")
        return -1 if value is None else int(value)

    def mark_escalation(self, seq: int) -> None:
        """Remember that the activity entry ``seq`` was sent to Claude."""
        self._put("last_escalation", seq)

    # ------------------------------------------------------------------ document reads (tools Claude uses)

    def document(self, kind: str, key: str) -> str | None:
        """The full text of a received document (invoice, PO, contract, credit note)."""
        record = self._ref(kind, key)
        return record.get("document") if record else None

    def vendor_emails(self, vendor_id: str) -> list[dict]:
        """Emails received from a vendor so far."""
        return [{k: e[k] for k in ("id", "from", "date", "subject", "body")}
                for e in self.ref["emails"].values() if e["vendor"] == vendor_id and self._visible(e)]

    def goods_receipts(self, po_id: str) -> list[str]:
        """Goods receipt documents recorded so far for a PO."""
        return [g["document"] for g in self.ref["goods_receipts"].values() if g["po"] == po_id and self._visible(g)]

    def payment_history(self, vendor_id: str) -> list[dict]:
        """Invoices already paid (seeded) or approved in this run for a vendor: used to spot duplicates."""
        paid = list(self.ref["payments"].get(vendor_id, []))
        paid += [{"invoice": k, "status": "approved"} for k, inv in self.ref["invoices"].items()
                 if inv["vendor_id"] == vendor_id and self.status(k) == "approved"]
        return paid


class InMemoryAPSystem(APSystem):
    """Local mode: reference data from accounts_payable/data/ap.json, run state in this process."""

    def __init__(self, reference: dict | None = None, run_id: str = "local") -> None:
        super().__init__(reference or load_reference(), run_id)
        self._state: dict[str, Any] = {}
        self._lists: dict[str, list[dict]] = {}

    def _get(self, key):
        """Run state lives in a dict in this process; it is gone when the process ends."""
        return self._state.get(key)

    def _put(self, key, value):
        """Store a run-state value in memory."""
        self._state[key] = value

    def _append(self, kind, item):
        """Append to an in-memory list; the sequence number is the item's position."""
        items = self._lists.setdefault(kind, [])
        items.append(item)
        return len(items) - 1

    def _list(self, kind, after=-1):
        """The in-memory list, from position ``after + 1``."""
        return self._lists.get(kind, [])[after + 1:]
