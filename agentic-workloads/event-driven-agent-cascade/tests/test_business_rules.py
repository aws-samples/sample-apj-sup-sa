# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Business rules enforced by the AP system for every layer (code, Decider-driven code and Claude)."""
import copy

from accounts_payable.ap_system import InMemoryAPSystem
from cascade import CascadeRouter, RoutingOutcome


def ap_at(clock="Wed 17:00", event_type=None, invoice_ids=()):
    ap = InMemoryAPSystem()
    ap.set_clock(clock)
    ap.begin_event("evt-test", event_type, invoice_ids)
    return ap


# ---------------------------------------------------------------------- approval needs a match or a manager

def test_claude_cannot_approve_an_unmatched_invoice():
    ap = ap_at()
    result = ap.approve("INV-4471", "vendor says the price was agreed by phone")  # by="llm"
    assert "error" in result and "manager decision" in result["error"]
    assert ap.status("INV-4471") != "approved"


def test_code_cannot_approve_an_unmatched_invoice_either():
    assert "error" in ap_at().approve("INV-4471", "test", by="code")


def test_claude_can_apply_a_manager_approval():
    ap = ap_at(event_type="manager_decision", invoice_ids=["INV-4471"])
    assert ap.approve("INV-4471", "manager approved a one-off price")["status"] == "approved"


def test_a_manager_decision_covers_only_the_invoices_it_names():
    ap = ap_at(event_type="manager_decision", invoice_ids=["INV-4480"])
    result = ap.approve("INV-4471", "manager approved it")  # INV-4471 fails the match and is not named
    assert "error" in result and "manager decision" in result["error"]
    assert ap.status("INV-4471") != "approved"
    ap.hold("INV-4471", "keep on hold")  # nor is a hold on it recorded as the manager's
    assert not ap.manager_hold("INV-4471")
    assert ap.approve("INV-4480", "manager approved it")["status"] == "approved"


def test_an_invoice_not_yet_received_cannot_be_approved():
    ap = ap_at("Mon 12:00")  # INV-9906 reaches the AP system on Tuesday at 15:00
    assert "error" in ap.match("INV-9906")
    for by in ("code", "llm"):
        result = ap.approve("INV-9906", "test", by=by)
        assert "error" in result and "not received" in result["error"]
    assert ap.status("INV-9906") == "open"


def test_matched_invoice_above_the_limit_needs_a_manager():
    ap = ap_at("Mon 15:00")
    assert ap.match("INV-9901")["matched"]
    ap.ref = copy.deepcopy(ap.ref)
    ap.ref["invoices"]["INV-9901"]["total"] = 20_000.0
    result = ap.approve("INV-9901", "matched", by="code")
    assert "error" in result and "approval limit" in result["error"]


def test_matched_invoice_within_the_limit_is_approved():
    ap = ap_at("Mon 15:00")
    assert ap.approve("INV-9901", "matched after GR-6620", by="code")["status"] == "approved"


# ---------------------------------------------------------------------- credit notes

def test_credit_note_only_for_its_own_invoice():
    ap = ap_at()
    result = ap.apply_credit("CN-220", "INV-4471")  # CN-220 is for INV-4480
    assert result["success"] is False and ap.credits("INV-4471") == []


def test_credit_note_applied_only_once():
    ap = ap_at()
    assert ap.apply_credit("CN-220", "INV-4480")["success"]
    assert ap.apply_credit("CN-220", "INV-4480")["success"] is False
    assert ap.credits("INV-4480") == ["CN-220"]


def test_one_credit_cannot_cover_several_overpriced_lines():
    ap = ap_at()
    ap.ref = copy.deepcopy(ap.ref)
    po = ap.ref["purchase_orders"]["PO-7740"]
    po["lines"].append(["DK-USB3", "USB3 docking station", 40, 99.0])
    inv = ap.ref["invoices"]["INV-4480"]
    inv["lines"].append(["DK-USB3", "USB3 docking station", 40, 109.0])  # the same $440 overcharge again
    ap.ref["goods_receipts"]["GR-5520"]["lines"].append(["DK-USB3", "USB3 docking station", 40])
    ap.apply_credit("CN-220", "INV-4480")  # $440 covers one line, not both ($880 in total)
    result = ap.match("INV-4480")
    assert not result["matched"] and any("still over in total" in i for i in result["issues"])


def test_an_under_priced_line_does_not_offset_an_over_priced_one():
    ap = ap_at()
    ap.ref = copy.deepcopy(ap.ref)
    ap.ref["purchase_orders"]["PO-7740"]["lines"].append(["DK-USB3", "USB3 docking station", 40, 109.0])
    ap.ref["invoices"]["INV-4480"]["lines"].append(["DK-USB3", "USB3 docking station", 40, 99.0])  # $10 under
    ap.ref["goods_receipts"]["GR-5520"]["lines"].append(["DK-USB3", "USB3 docking station", 40])
    result = ap.match("INV-4480")  # DK-USB4 is still $10 over the PO
    assert not result["matched"]
    assert any(i.startswith("price DK-USB4") for i in result["issues"])
    assert not any("DK-USB3" in i for i in result["issues"])
    assert "error" in ap.approve("INV-4480", "matched", by="code")


# ---------------------------------------------------------------------- a manager's hold sticks

def test_manager_hold_blocks_auto_approval_and_asks_the_manager_once():
    ap = ap_at("Mon 12:00")
    ap.hold("INV-9901", "manager decision: hold until the paper quality is checked", by="manager")
    ap.set_clock("Mon 15:00")  # the rest of the goods arrive; the match now passes
    assert ap.match("INV-9901")["matched"]
    router = CascadeRouter(ap, escalate=lambda m, v: "")
    out = RoutingOutcome(event_id="evt-test")
    router._approve_if_matched("INV-9901", out, "matched after GR-6620")
    assert ap.status("INV-9901") == "on_hold" and out.actions == ["ask the AP manager to release INV-9901"]
    assert [c["tool"] for c in ap.calls()].count("ask_manager") == 1
    router._approve_if_matched("INV-9901", out, "matched again")  # asked once per hold, not on every event
    assert [c["tool"] for c in ap.calls()].count("ask_manager") == 1
    assert "error" in ap.approve("INV-9901", "matched")  # Claude cannot release it either
    assert "error" in ap.approve("INV-9901", "matched", by="code")


def test_manager_hold_without_a_match_does_not_ask():
    ap = ap_at("Mon 12:00")  # INV-9901 is still short-delivered
    ap.hold("INV-9901", "manager hold", by="manager")
    router = CascadeRouter(ap, escalate=lambda m, v: "")
    out = RoutingOutcome(event_id="evt-test")
    router._approve_if_matched("INV-9901", out, "re-match")
    assert "ask_manager" not in [c["tool"] for c in ap.calls()]


def test_only_a_manager_decision_releases_a_hold():
    ap = ap_at("Mon 15:00")
    ap.hold("INV-9901", "manager hold", by="manager")
    ap.begin_event("evt-release", "manager_decision", ["INV-9901"])  # the manager's release, applied by code or Claude
    assert ap.approve("INV-9901", "manager released the hold")["status"] == "approved"
