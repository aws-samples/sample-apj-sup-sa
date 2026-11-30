# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The AP system: deterministic matching, business rules, the run clock and per-run state."""
from accounts_payable.ap_system import InMemoryAPSystem, to_iso


def test_to_iso():
    assert to_iso("Mon 09:00") == "2026-11-02T09:00" and to_iso("Tue 15:00") == "2026-11-03T15:00"
    assert to_iso("2026-11-03T15:00") == "2026-11-03T15:00"


def test_clock_hides_records_received_later():
    ap = InMemoryAPSystem()
    ap.set_clock("Mon 08:00")
    assert ap.exception("EX-01") is None and ap.vendor_emails("V-ACME") == []
    ap.set_clock("Mon 11:40")
    assert ap.exception("EX-01")["invoice"] == "INV-4471"
    assert [e["id"] for e in ap.vendor_emails("V-ACME")] == ["MAIL-4", "MAIL-1"] or {e["id"] for e in ap.vendor_emails("V-ACME")} == {"MAIL-4", "MAIL-1"}


def test_price_mismatch_until_credit_note_applied():
    ap = InMemoryAPSystem()
    ap.set_clock("Wed 17:00")
    assert not ap.match("INV-4480")["matched"]
    ap.apply_credit("CN-220", "INV-4480", by="code")
    assert ap.match("INV-4480")["matched"]


def test_short_delivery_matches_after_late_goods_receipt():
    ap = InMemoryAPSystem()
    ap.set_clock("Mon 12:00")
    assert any("quantity" in i for i in ap.match("INV-9901")["issues"])
    ap.set_clock("Mon 15:00")
    assert ap.match("INV-9901")["matched"]


def test_tax_and_unmatched_line_and_duplicate():
    ap = InMemoryAPSystem()
    ap.set_clock("Wed 17:00")
    assert any("tax" in i for i in ap.match("INV-9905")["issues"])
    assert any("not on purchase order" in i for i in ap.match("INV-7003")["issues"])
    assert any("duplicate of INV-4480" in i for i in ap.match("INV-4502")["issues"])


def test_approved_invoice_changes_only_by_manager_decision():
    ap = InMemoryAPSystem()
    ap.approve("INV-4471", "manager decision mgr-1", by="manager")
    assert "only a manager decision" in ap.hold("INV-4471", "price mismatch")["error"]
    assert ap.status("INV-4471") == "approved" and ap.match("INV-4471")["basis"].startswith("approved by manager")


def test_runs_are_isolated():
    a, b = InMemoryAPSystem(run_id="a"), InMemoryAPSystem(run_id="b")
    a.hold("INV-4471", "x", by="code")
    assert a.status("INV-4471") == "on_hold" and b.status("INV-4471") == "open"


def test_documents_are_large_enough_to_matter():
    ap = InMemoryAPSystem()
    assert len(ap.ref["invoices"]["INV-4471"]["document"]) // 4 > 1500
    assert len(ap.ref["contracts"]["V-ACME"]["document"]) // 4 > 2000
