# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Cascade routing with a fake Decider and no Claude: which layer handles each event."""
import json
from pathlib import Path

from accounts_payable.ap_system import InMemoryAPSystem
from cascade import CascadeRouter, DeciderAnswer, DeciderError

STREAM = json.loads((Path(__file__).resolve().parent.parent / "eval" / "events" / "ap_week.json").read_text())


class ScriptedDecider:
    """Returns the expected label for each event; confidence is configurable."""

    def __init__(self, confidence=0.97):
        self.confidence = confidence
        self.calls = 0
        self.next = None
        self.fail = False

    def ask(self, state, questions):
        if self.fail:
            raise DeciderError("down")
        self.calls += 1
        noul, choice = {}, {}
        for qid, q in questions.items():
            if q["type"] == "noul":
                noul[qid] = 0.95 if self.next == "yes" else 0.05
            else:
                label = self.next.get(qid) if isinstance(self.next, dict) else self.next
                choice[qid] = (label, self.confidence)
        return DeciderAnswer(noul=noul, choice=choice, latency_ms=1.0, raw={})


def run_stream(decider, escalations):
    backend = InMemoryAPSystem()
    cascade = CascadeRouter(backend, escalate=lambda m, vendor: escalations.append(m) or "LLM handled", decider=decider)
    outs = []
    for event in STREAM["events"]:
        exp = event["expected"]
        answer = exp.get("answer")
        if event["type"] == "manager_decision" and answer:
            decider.next = {k.split("=")[0].replace("-", "_"): k.split("=")[1] for k in answer.split(", ")}
        else:
            decider.next = answer if answer else "unrelated"
        outs.append(cascade.handle(event))
    return backend, outs


def test_routine_events_never_reach_claude():
    escalations = []
    backend, outs = run_stream(ScriptedDecider(), escalations)
    layers = [o.layer for o in outs]
    assert layers.count("code") == 18
    assert layers.count("llm") == 4  # MAIL-1 and MAIL-5 disputes, CN-221 partial credit, the report
    assert outs[-1].layer == "llm"  # the report
    st = backend.statuses()
    assert st["INV-9901"] == "approved"  # goods receipt -> rematch -> approve, by code
    assert st["INV-4502"] == "rejected"  # duplicate, by code
    assert st["INV-9905"] == "rejected" and st["INV-9906"] == "approved"
    assert st["INV-4480"] == "approved"  # credit note applied -> manager asked -> manager releases
    assert backend.basis("INV-4480").startswith("approved by manager")
    assert st["INV-7003"] == "on_hold"
    assert len(backend.activity()) == 31  # every event is in the activity log


def test_code_never_asks_decider_about_identity():
    decider = ScriptedDecider()
    run_stream(decider, [])
    assert decider.calls == 7 + 2 + 3  # 7 emails, 2 credit notes, 3 manager decisions; nothing else


def test_low_confidence_escalates():
    escalations = []
    _, outs = run_stream(ScriptedDecider(confidence=0.5), escalations)
    for o in outs:
        if o.answer is not None and o.confidence is not None and o.confidence < 0.9:
            assert o.layer == "llm"


def test_decider_outage_escalates_instead_of_guessing():
    decider = ScriptedDecider()
    decider.fail = True
    _, outs = run_stream(decider, [])
    judged = [o for o, e in zip(outs, STREAM["events"]) if e["type"] in ("vendor_email", "credit_note", "manager_decision")]
    assert judged and all(o.layer == "llm" for o in judged)


def test_partial_credit_note_is_escalated():
    escalations = []
    _, outs = run_stream(ScriptedDecider(), escalations)
    cn221 = next(o for o, e in zip(outs, STREAM["events"]) if e.get("credit_note_id") == "CN-221")
    assert cn221.layer == "llm" and "does not cover" in cn221.why


def test_escalations_carry_a_digest_of_what_code_did():
    escalations = []
    run_stream(ScriptedDecider(), escalations)
    # Each code/Decider action is reported once, in the next escalation after it.
    assert sum("approve INV-4471" in m for m in escalations) == 1
    assert all("handled without you" in m for m in escalations[1:])


def test_every_decider_answer_has_a_route():
    """An option added in decider_questions.yaml needs an action in routing_policy.yaml, and vice versa."""
    import yaml

    from cascade.decider_questions import QUESTIONS

    policy = yaml.safe_load((Path(__file__).resolve().parents[1] / "cascade" / "routing_policy.yaml").read_text())
    for event_type, route in policy["routes"].items():
        if "question" not in route:
            continue
        spec = QUESTIONS[route["question"]]
        labels = set(spec["criteria"]) if spec["type"] == "choice" else {"yes", "no"}
        assert labels == set(route["when"]), f"{event_type}: options {labels} vs routes {set(route['when'])}"
