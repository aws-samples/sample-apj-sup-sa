# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The questions the router asks Strands Decider.

A Decider request is a short *state* (the text to judge) and one or more closed *questions*. Each
question is either:

* ``noul`` (yes/no): the answer is P(yes), between 0 and 1;
* ``choice``: pick one of the listed options; the answer is the option and a confidence.

Keep states short and options explicit: Decider is a small model built for judgments on short
text, not for reading long documents. Identity (which invoice, which exception) is never asked;
code resolves it from IDs before Decider is called.

Each builder returns ``(state, questions, read)``. ``read(answer)`` turns the Decider response into
``{key: (label, confidence)}``: key ``"*"`` for one-answer questions, the invoice ID for per-invoice ones.
"""
from __future__ import annotations

# The four things a vendor email can be saying, each with a one-line description Decider uses.
EMAIL_INTENT = {
    "pay_as_invoiced": "insists the invoice is correct and asks to be paid as issued",
    "will_issue_credit": "agrees to send a credit note or corrected invoice",
    "delivery_update": "says goods were shipped or will arrive",
    "unrelated": "general news, marketing or nothing about any invoice",
}


def email_intent(email: dict, _invoices: list[str]):
    """What is this vendor email saying? One ``choice`` question over EMAIL_INTENT."""
    state = f"VENDOR EMAIL\nSubject: {email['subject']}\nBody: {email['body']}"
    questions = {"intent": {"type": "choice", "instructions": "What is the vendor email asking for or saying?",
                            "criteria": EMAIL_INTENT}}

    def read(answer):
        return {"*": answer.choice["intent"]}

    return state, questions, read


def covers_full_overcharge(credit_note_text: str, overcharge: float):
    """Does this credit note cover the overcharge? One yes/no question.

    Code computes the overcharge and puts it in the state, so Decider compares two amounts in text
    instead of doing arithmetic. The yes/no probability becomes a label: "yes" if P(yes) >= 0.5, with
    confidence P(yes); otherwise "no", with confidence 1 - P(yes).
    """
    state = f"CREDIT NOTE\n{credit_note_text}\n\nOVERCHARGE ON THE INVOICE (including GST): ${overcharge:.2f}"
    questions = {"full": {"type": "noul",
                          "instructions": f"Does the credit note fully cover the overcharge of ${overcharge:.2f} including GST?"}}

    def read(answer):
        p = answer.noul["full"]
        return {"*": ("yes", p) if p >= 0.5 else ("no", 1 - p)}

    return state, questions, read


def decision_per_invoice(text: str, invoices: list[str]):
    """What did the manager decide for each invoice? One ``choice`` question per invoice, in one call.

    A single message often covers several invoices ("approve INV-4471, hold INV-4480"), so asking per
    invoice avoids forcing one answer onto two decisions.
    """
    state = f"MANAGER MESSAGE: '{text}'"
    questions = {inv.replace("-", "_"): {"type": "choice",
                                        "instructions": f"What does the manager decide for invoice {inv}?",
                                        "criteria": {"approve": "", "hold": "", "reject": ""}}
                 for inv in invoices}

    def read(answer):
        return {inv: answer.choice[inv.replace("-", "_")] for inv in invoices}

    return state, questions, read
