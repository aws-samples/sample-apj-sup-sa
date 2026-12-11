# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The cascade router: decides which layer handles each incoming event, cheapest first.

    event ──► 1. code     resolve identity from the IDs in the event; run deterministic steps
              2. Decider  routine judgments on short text, acted on only above the confidence threshold
              3. Claude   reasoning, and anything Decider is unsure about

How one event flows through ``CascadeRouter.handle``:

1. Set the AP system's clock to the event's time and note which event is being handled
   (every action taken is then attributed to this event in the activity log).
2. Look up the event type in ``routing_policy.yaml`` and call the matching ``_on_<type>`` handler.
3. The handler resolves identity in code (which exception, invoice or PO), then either
   * acts in code (for example re-runs the 3-way match and approves), or
   * asks Strands Decider a closed question and, if confident, acts in code on the answer, or
   * escalates to Claude with the reason.
4. Record the outcome in the activity log, the shared record of what every layer did.

The router keeps no state of its own; the clock, invoice statuses and activity log live in the
``APSystem`` (accounts_payable/ap_system.py). That is what lets the same router run in a notebook
or in AWS Lambda, where each event may be handled by a different process.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from . import decider_questions as Q
from .decider_client import DeciderClient, DeciderError

POLICY_FILE = Path(__file__).resolve().parent / "routing_policy.yaml"
INVOICE_ID = re.compile(r"\bINV-\d{4}\b")  # how invoice IDs look inside free text such as emails

# The escalation callback: escalate(message, vendor_id) -> the reply from Claude.
# vendor_id lets the caller keep one Claude conversation per vendor ("all" for reports).
# Locally it calls a Strands agent in process; in the cloud it invokes AgentCore Runtime.
Escalate = Callable[[str, str], str]


@dataclass
class RoutingOutcome:
    """What happened to one event. Stored in the activity log and shown in the notebook."""

    event_id: str
    layer: str = "code"  # which layer handled it: "code", "decider" or "llm" (Claude)
    answer: str | None = None  # the Decider answer, when Decider was asked
    confidence: float | None = None  # the Decider confidence in that answer
    actions: list[str] = field(default_factory=list)  # what code did, e.g. ["approve INV-9901"]
    why: str | None = None  # why it was escalated to Claude, if it was
    reply: str = ""  # the reply from Claude, if escalated
    decider_ms: float = 0.0  # time spent in Decider


class CascadeRouter:
    """Routes each AP event to code, Strands Decider or Claude.

    Args:
        ap: the AP system (``InMemoryAPSystem`` locally, ``DynamoAPSystem`` in the cloud).
        escalate: callback that sends a message to Claude and returns its reply (see ``Escalate``).
        decider: client for Strands Decider (local server or SageMaker endpoint).
        policy: routing rules; defaults to ``routing_policy.yaml``.
    """

    def __init__(self, ap: Any, escalate: Escalate, decider: DeciderClient | None = None, policy: dict | None = None) -> None:
        self.ap = ap
        self.escalate_fn = escalate
        self.decider = decider or DeciderClient()
        self.policy = policy or yaml.safe_load(POLICY_FILE.read_text())
        # A Decider answer is acted on automatically only at or above this confidence.
        self.threshold = float(self.policy["confidence_threshold"])

    # ------------------------------------------------------------------ entry point

    def handle(self, event: dict) -> RoutingOutcome:
        """Route one event and return what happened. Called once per event, in time order."""
        # "Now" is the event's time: records received later (e.g. tomorrow's email) stay invisible.
        self.ap.set_clock(event["at"])
        # A manager decision may override the approval checks, but only for the invoices it names.
        scope = self._invoices(event) if event["type"] == "manager_decision" else ()
        self.ap.begin_event(event["id"], event["type"], scope)
        out = RoutingOutcome(event_id=event["id"])

        route = self.policy["routes"].get(event["type"])
        if route is None:
            # Unknown event types are never guessed at: Claude gets them.
            self._escalate(event, out, "no route for this event type", self._invoices(event))
        else:
            # One handler per event type, e.g. "goods_receipt" -> _on_goods_receipt.
            getattr(self, f"_on_{event['type']}")(event, route, out)

        # The activity log is how the layers stay consistent: Claude is shown what code and
        # Decider did since its last turn, and the evaluation reads outcomes from here.
        seq = self.ap.log_activity(asdict(out))
        if out.layer == "llm":
            self.ap.mark_escalation(seq)
        return out

    # ------------------------------------------------------------------ layer 1: identity, in code

    def _invoices(self, event: dict) -> list[str]:
        """Which invoices the event is about, from the IDs it carries. Never asked of a model."""
        if "invoice_ids" in event:  # e.g. a manager decision about two invoices
            return list(event["invoice_ids"])
        if "invoice_id" in event:  # e.g. a credit note or corrected invoice
            return [event["invoice_id"]]
        if "exception_id" in event:  # a new exception points to one invoice
            return [self.ap.ref["exceptions"][event["exception_id"]]["invoice"]]
        if "email_id" in event:  # a vendor email: find invoice IDs in its subject and body
            email = self.ap.ref["emails"][event["email_id"]]
            return sorted(set(INVOICE_ID.findall(email["subject"] + " " + email["body"])))
        return []

    def _vendor(self, event: dict, invoices: list[str]) -> str:
        """Which vendor's Claude conversation an escalation belongs to ("all" for reports)."""
        if event["type"] == "report_request":
            return "all"
        if "email_id" in event:
            return self.ap.vendor_of(email_id=event["email_id"])
        return self.ap.vendor_of(invoice_id=invoices[0]) if invoices else "all"

    # ------------------------------------------------------------------ event handlers

    def _on_new_exception(self, event: dict, route: dict, out: RoutingOutcome) -> None:
        """A new exception (price, quantity, tax, unknown line, possible duplicate): handled in code.

        The policy maps each exception type to an action. Most put the invoice on hold and, where
        the vendor must act, send a templated email. A possible duplicate is rejected only if the
        3-way match confirms it; otherwise Claude looks at it.
        """
        ex = self.ap.exception(event["exception_id"])
        if ex is None:
            return self._escalate(event, out, f"exception {event['exception_id']} not found", [])
        inv, vendor = ex["invoice"], ex["vendor"]
        action = route["by_exception_type"][ex["type"]]["action"]

        if action == "reject_if_duplicate":
            dup = [i for i in self.ap.match(inv)["issues"] if i.startswith("duplicate of")]
            if not dup:
                return self._escalate(event, out, "possible duplicate not confirmed by matching", [inv])
            self.ap.reject(inv, dup[0], by="code")
            out.actions.append(f"reject {inv}")
            return

        self.ap.hold(inv, ex["details"], by="code")
        out.actions.append(f"hold {inv}")
        # Templated requests to the vendor, per action in the policy (none for quantity mismatches,
        # which resolve themselves when the rest of the goods arrive).
        request = {
            "hold_and_request_credit": ("Credit note request", f"Invoice {inv} is above the contract price: {ex['details']} Please issue a credit note for the difference."),
            "hold_and_request_corrected_invoice": ("Corrected invoice request", f"Invoice {inv}: {ex['details']} Please send a corrected invoice."),
            "hold_and_request_justification": ("Invoice query", f"Invoice {inv}: {ex['details']} Please justify the charge or issue a credit note."),
        }.get(action)
        if request:
            self.ap.email_vendor(vendor, f"{request[0]} {inv}", request[1], by="code")
            out.actions.append(f"email {vendor}")

    def _on_goods_receipt(self, event: dict, route: dict, out: RoutingOutcome) -> None:
        """Goods arrived for a PO: re-run the match for its open exceptions and approve what now matches."""
        for ex_id in self.ap.open_exceptions(po_id=event["po_id"]):
            self._approve_if_matched(self.ap.ref["exceptions"][ex_id]["invoice"], out, f"matched after {event['goods_receipt_id']}")

    def _on_corrected_invoice(self, event: dict, route: dict, out: RoutingOutcome) -> None:
        """A corrected invoice replaces a wrong one: reject the old one, match and approve the new one."""
        new, old = event["invoice_id"], event["supersedes"]
        self.ap.reject(old, f"superseded by corrected invoice {new}", by="code")
        out.actions.append(f"reject {old}")
        self._approve_if_matched(new, out, f"corrected invoice replacing {old}")

    def _on_vendor_email(self, event: dict, route: dict, out: RoutingOutcome) -> None:
        """A vendor email: code finds the invoices, Decider judges what the email says.

        Decider picks one of four intents (pay as invoiced, will issue credit, delivery update,
        unrelated). Routine intents are handled in code; "pay as invoiced" disputes the exception
        and always goes to Claude, as does any answer below the confidence threshold.
        """
        email = self.ap.ref["emails"][event["email_id"]]
        invoices = self._invoices(event)
        label = self._judge(event, out, *Q.email_intent(email, invoices))
        if out.layer == "llm":  # Decider unavailable: already escalated
            return
        if label is None:  # Decider answered, but not confidently enough to act on
            return self._escalate(event, out, f"low confidence ({out.confidence:.3f}) on the email's intent", invoices)
        self._act(route["when"][label], event, out, invoices)

    def _on_credit_note(self, event: dict, route: dict, out: RoutingOutcome) -> None:
        """A credit note: Decider judges whether it covers the overcharge; code applies it if so.

        Code computes the overcharge (price difference plus GST) and puts it in the question, so
        Decider compares two amounts in short text rather than doing arithmetic.
        """
        inv, cn_id = event["invoice_id"], event["credit_note_id"]
        document = self.ap.document("credit_notes", cn_id)
        if document is None:
            return self._escalate(event, out, f"credit note {cn_id} not found", [inv])
        label = self._judge(event, out, *Q.covers_full_overcharge(document, self.ap.overcharge(inv)))
        if out.layer == "llm":
            return
        if label is None:
            return self._escalate(event, out, f"low confidence ({out.confidence:.3f}) on the credit note", [inv])
        decision = route["when"][label]
        if decision["action"] == "apply_credit_and_rematch":
            self.ap.apply_credit(cn_id, inv, by="code")
            out.actions.append(f"apply {cn_id} to {inv}")
            self._approve_if_matched(inv, out, f"matched after credit note {cn_id}")
        else:  # a partial credit: Claude decides what to do
            self._act(decision, event, out, [inv])

    def _on_manager_decision(self, event: dict, route: dict, out: RoutingOutcome) -> None:
        """A manager's decision about one or more invoices: one Decider call, one question per invoice.

        Each invoice gets approve / hold / reject. If any answer is below the threshold, the whole
        event goes to Claude, so a decision is never half-applied.
        """
        invoices = self._invoices(event)
        state, qs, read = Q.decision_per_invoice(event["text"], invoices)
        answers = self._ask(event, out, state, qs, read)
        if answers is None:  # Decider unavailable: already escalated
            return
        low = {inv: c for inv, (_, c) in answers.items() if c < self.threshold}
        if low:
            out.confidence = min(low.values())
            return self._escalate(event, out, f"low confidence on the manager's decision for {', '.join(low)}", invoices)
        out.layer, out.confidence = "decider", min(c for _, c in answers.values())
        out.answer = ", ".join(f"{inv}={label}" for inv, (label, _) in answers.items())
        for inv, (label, _) in answers.items():
            action = route["when"][label]["action"]
            # Keep the manager's words: a hold's condition ("until Acme issues a credit note") is in the text.
            note = f"manager decision {event.get('request_id', '')}: {event['text']}"
            # by="manager": this is the one path allowed to change an approved or rejected invoice.
            if action == "approve":
                self.ap.approve(inv, note, by="manager")
            elif action == "reject":
                self.ap.reject(inv, note, by="manager")
            else:  # keep_on_hold: record the manager's hold, so a later goods receipt cannot auto-approve it
                self.ap.hold(inv, note, by="manager")
            out.actions.append(f"{label} {inv}")

    def _on_report_request(self, event: dict, route: dict, out: RoutingOutcome) -> None:
        """A written report is reasoning and writing: always Claude, given the current statuses by code."""
        facts = {inv: s for inv, s in self.ap.statuses().items() if s != "open"}
        self._escalate(event, out, route["why"], list(facts), extra=f"Current invoice statuses: {facts}")

    # ------------------------------------------------------------------ layer 2: Decider, behind a confidence gate

    def _ask(self, event, out, state, qs, read):
        """Ask Decider one or more questions in a single call. If Decider is down, escalate instead of guessing."""
        try:
            answer = self.decider.ask(state, qs)
        except DeciderError as exc:
            self._escalate(event, out, f"Decider unavailable: {exc}", self._invoices(event))
            return None
        out.decider_ms += answer.latency_ms
        return read(answer)

    def _judge(self, event, out, state, qs, read) -> str | None:
        """Ask a one-answer question. Returns the answer if confident enough to act on, else None."""
        result = self._ask(event, out, state, qs, read)
        if result is None:
            return None
        label, confidence = result["*"]
        out.answer, out.confidence = label, confidence
        if confidence < self.threshold:
            return None  # the caller escalates; the answer is kept in the outcome for the record
        out.layer = "decider"
        return label

    def _act(self, decision: dict, event: dict, out: RoutingOutcome, invoices: list[str]) -> None:
        """Carry out the action the policy assigns to a Decider answer."""
        action = decision["action"]
        if action == "escalate":
            self._escalate(event, out, decision["why"], invoices)
        elif action == "keep_on_hold":
            out.actions.append("keep on hold " + ", ".join(invoices))
        elif action == "ignore":
            out.actions.append("ignore")

    def _approve_if_matched(self, inv: str, out: RoutingOutcome, note: str) -> None:
        """Approve an invoice in code only if the 3-way match passes and it is within the auto-approve limit."""
        result = self.ap.match(inv)
        total = self.ap.ref["invoices"][inv]["total"]
        within_limit = total <= self.policy["auto_approve_max_total"]
        if self.ap.manager_hold(inv):
            # Only the manager releases their own hold. Code asks once the invoice matches; it never decides
            # that the manager's condition is met (it may be something no event reports).
            if result.get("matched") and within_limit and self.ap.request_release(
                    inv, f"{inv} now passes the 3-way match ({note}). You put it on hold: "
                         f"'{self.ap.basis(inv)}'. Release the hold and approve {inv}?", by="code"):
                out.actions.append(f"ask the AP manager to release {inv}")
            else:
                out.actions.append(f"still on hold {inv}: the AP manager decided to hold it")
        elif result.get("matched") and within_limit:
            self.ap.approve(inv, note, by="code")
            out.actions.append(f"approve {inv}")
        else:
            out.actions.append(f"still on hold {inv}: {'; '.join(result.get('issues', [])) or 'above auto-approve limit'}")

    # ------------------------------------------------------------------ layer 3: Claude

    def _escalate(self, event: dict, out: RoutingOutcome, why: str, invoices: list[str], extra: str = "") -> None:
        """Send the event to Claude, with the IDs code resolved, why it was routed, and a digest of
        what code and Decider did since the last escalation (read from the activity log), so Claude can
        avoid undoing or repeating another layer's work."""
        if out.layer == "llm":  # already escalated for this event
            return
        out.layer, out.why = "llm", why
        handled = [a for a in self.ap.activity(after=self.ap.last_escalation()) if a["layer"] != "llm" and a["actions"]]
        digest = "".join(f"\n- {a['event_id']} ({a['layer']}): {'; '.join(a['actions'])}" for a in handled)
        message = (
            f"EVENT {event['at']} {event['type']}: {event['text']}\n"
            f"Resolved by code: invoices {invoices or 'none'}; statuses "
            f"{ {i: self.ap.status(i) for i in invoices} }. {extra}\n"
            f"Routed to you because: {why}. Act with the tools, then reply briefly."
            + (f"\nSince your last turn, these events were handled without you:{digest}" if digest else "")
        )
        out.reply = self.escalate_fn(message, self._vendor(event, invoices))
