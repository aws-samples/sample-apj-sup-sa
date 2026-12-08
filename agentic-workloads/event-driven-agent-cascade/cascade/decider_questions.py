# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The questions the router asks Strands Decider.

The wording and the options live in ``decider_questions.yaml``, so you can change a question without
changing code. This module fills in the values code resolved and reads the answers.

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

from pathlib import Path

import yaml

QUESTIONS_FILE = Path(__file__).resolve().parent / "decider_questions.yaml"
QUESTIONS: dict = yaml.safe_load(QUESTIONS_FILE.read_text())

# The four things a vendor email can be saying, each with a one-line description Decider uses.
EMAIL_INTENT: dict[str, str] = QUESTIONS["email_intent"]["criteria"]


def _question(spec: dict, **values) -> dict:
    """One Decider question from its spec, with ``{placeholders}`` in the instructions filled in."""
    question = {"type": spec["type"], "instructions": spec["instructions"].format(**values)}
    if spec["type"] == "choice":
        question["criteria"] = dict(spec["criteria"])
    return question


def email_intent(email: dict, _invoices: list[str]):
    """What is this vendor email saying? One ``choice`` question over EMAIL_INTENT."""
    spec = QUESTIONS["email_intent"]
    state = spec["state"].format(subject=email["subject"], body=email["body"])
    questions = {spec["key"]: _question(spec)}

    def read(answer):
        return {"*": answer.choice[spec["key"]]}

    return state, questions, read


def covers_full_overcharge(credit_note_text: str, overcharge: float):
    """Does this credit note cover the overcharge? One yes/no question.

    Code computes the overcharge and puts it in the state, so Decider compares two amounts in text
    instead of doing arithmetic. The yes/no probability becomes a label: "yes" if P(yes) >= 0.5, with
    confidence P(yes); otherwise "no", with confidence 1 - P(yes).
    """
    spec = QUESTIONS["covers_full_overcharge"]
    state = spec["state"].format(credit_note=credit_note_text, overcharge=overcharge)
    questions = {spec["key"]: _question(spec, overcharge=overcharge)}

    def read(answer):
        p = answer.noul[spec["key"]]
        return {"*": ("yes", p) if p >= 0.5 else ("no", 1 - p)}

    return state, questions, read


def decision_per_invoice(text: str, invoices: list[str]):
    """What did the manager decide for each invoice? One ``choice`` question per invoice, in one call.

    A single message often covers several invoices ("approve INV-4471, hold INV-4480"), so asking per
    invoice avoids forcing one answer onto two decisions.
    """
    spec = QUESTIONS["decision_per_invoice"]
    state = spec["state"].format(text=text)
    questions = {inv.replace("-", "_"): _question(spec, invoice=inv) for inv in invoices}

    def read(answer):
        return {inv: answer.choice[inv.replace("-", "_")] for inv in invoices}

    return state, questions, read
