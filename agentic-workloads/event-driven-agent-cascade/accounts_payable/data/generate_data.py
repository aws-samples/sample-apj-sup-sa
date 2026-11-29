# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Generate the synthetic accounts payable dataset (accounts_payable/data/ap.json). All names are fictional.

    python accounts_payable/data/generate_data.py
"""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent / "ap.json"

BUYER = "Northwind Retail Pty Ltd, 200 Harbour St, Sydney NSW 2000, ABN 12 345 678 901"
BOILERPLATE_TERMS = (
    "Payment terms: net 30 days from invoice date. Late payments may incur interest at 1.5% per month. "
    "Goods remain the property of the supplier until paid in full. Please quote the invoice number with "
    "every remittance. Claims for shortages or damage must be made within 7 days of delivery. "
)


def invoice_doc(inv):
    """Render a supplier invoice as text (lines, totals, remittance details, terms) and set its total."""
    lines = [f"TAX INVOICE {inv['id']}", f"Supplier: {inv['vendor_name']} ({inv['vendor_id']})", f"Bill to: {BUYER}",
             f"Invoice date: {inv['date']}   Due date: {inv['due']}   Customer PO: {inv['po']}", "", "LINE ITEMS"]
    subtotal = 0.0
    for n, (sku, desc, qty, price) in enumerate(inv["lines"], 1):
        amount = round(qty * price, 2)
        subtotal += amount
        lines.append(f"{n:>2}. {sku:<10} {desc:<38} qty {qty:>4} x ${price:>8.2f} = ${amount:>10.2f}")
    gst = round(subtotal * inv.get("gst_rate", 0.10), 2)
    lines += ["", f"Subtotal: ${subtotal:.2f}", f"GST ({int(inv.get('gst_rate', 0.10) * 100)}%): ${gst:.2f}",
              f"TOTAL DUE: ${subtotal + gst:.2f}", "", "REMITTANCE ADVICE",
              f"Bank: Example Bank, BSB 062-000, Account {inv['bank']}", f"Reference: {inv['id']}", ""]
    lines += [BOILERPLATE_TERMS * 6, "", "DELIVERY NOTES"]
    lines += [f"- Carton {c:02d}: packed and sealed at {inv['vendor_name']} warehouse, batch B{inv['id'][-4:]}{c:02d}, "
              "inspected for damage, labelled with the customer PO and handed to the carrier." for c in range(1, 41)]
    inv["total"] = round(subtotal + gst, 2)
    return "\n".join(lines)


def po_doc(po):
    """Render a purchase order as text."""
    lines = [f"PURCHASE ORDER {po['id']}", f"Buyer: {BUYER}", f"Supplier: {po['vendor_name']} ({po['vendor_id']})",
             f"Order date: {po['date']}   Contract: {po['contract']}", "", "ORDERED ITEMS"]
    for n, (sku, desc, qty, price) in enumerate(po["lines"], 1):
        lines.append(f"{n:>2}. {sku:<10} {desc:<38} qty {qty:>4} at agreed price ${price:>8.2f}")
    lines += ["", "Prices are as per the contract named above. Any price variation requires a written contract "
              "amendment signed by both parties before invoicing.", "Deliver to: Northwind DC, 14 Depot Rd, Sydney."]
    lines += ["Approval chain: requested by store operations, approved by category manager, released by procurement."] * 4
    return "\n".join(lines)


def gr_doc(gr):
    """Render a goods receipt as text."""
    lines = [f"GOODS RECEIPT {gr['id']}", f"PO: {gr['po']}   Received: {gr['date']}   Dock: {gr['dock']}"]
    for sku, desc, qty in gr["lines"]:
        lines.append(f"- {sku:<10} {desc:<38} received qty {qty:>4}, condition good")
    lines.append("Received and counted by DC receiving team; quantities verified against the delivery docket.")
    return "\n".join(lines)


def contract_doc(c):
    """Render a supply agreement (price list and clauses) as text."""
    lines = [f"MASTER SUPPLY AGREEMENT {c['id']}", f"Between {BUYER} and {c['vendor_name']} ({c['vendor_id']}).",
             f"Term: {c['term']}.", "", "SCHEDULE A - PRICE LIST (fixed for the term unless amended under clause 4.2)"]
    for sku, desc, price in c["prices"]:
        lines.append(f"  {sku:<10} {desc:<38} ${price:>8.2f} per unit")
    clauses = [
        ("4.1 Pricing", "Unit prices are fixed as listed in Schedule A for the term of this agreement."),
        ("4.2 Price changes", "Prices may change only by a written amendment signed by authorised representatives "
         "of both parties. Emails, quotes or verbal agreements do not change prices. An amendment takes effect from "
         "the date stated in it and never applies to orders placed before that date."),
        ("4.3 Credits", "Where the supplier invoices above the agreed price, it shall issue a credit note for the "
         "difference within 14 days of a written request."),
        ("5.1 Quantities", "The buyer pays only for quantities received and accepted at the delivery dock."),
        ("5.2 Short deliveries", "Short-delivered quantities may be invoiced only once delivered and received."),
        ("6.1 Duplicate invoices", "Each delivery may be invoiced once. A second invoice for the same goods is void."),
        ("7.1 Tax", "Invoices must show GST at the prevailing rate of 10%. Incorrect tax requires a corrected invoice."),
        ("8.1 Warranty", "Goods are warranted free of defects for 12 months from delivery."),
        ("9.1 Liability", "Each party's liability is limited to the value of the relevant purchase order."),
        ("10.1 Termination", "Either party may terminate on 60 days' written notice."),
        ("11.1 Governing law", "This agreement is governed by the laws of New South Wales."),
    ]
    for title, text in clauses:
        lines += ["", f"Clause {title}", text, ("This clause is read together with the definitions in clause 1 and the "
                  "order of precedence in clause 2; where there is inconsistency, Schedule A prevails for prices. Notices "
                  "under this clause must be in writing and sent to the contract manager named in Schedule B. ") * 3]
    return "\n".join(lines)


ACME = {"vendor_id": "V-ACME", "vendor_name": "Acme Components Pty Ltd"}
GLOBEX = {"vendor_id": "V-GLOBEX", "vendor_name": "Globex Office Supplies"}
INITECH = {"vendor_id": "V-INITECH", "vendor_name": "Initech Logistics"}

contracts = {
    "V-ACME": {"id": "MSA-ACME-2026", **ACME, "term": "1 January 2026 to 31 December 2026",
               "prices": [("CH-65W", "65W USB-C laptop charger", 25.00), ("DK-USB4", "USB4 docking station", 179.00),
                          ("CB-2M", "2 m USB-C cable", 6.50)]},
    "V-GLOBEX": {"id": "MSA-GLOBEX-2026", **GLOBEX, "term": "1 March 2026 to 28 February 2027",
                 "prices": [("PP-A4", "A4 copy paper, ream of 500", 6.20), ("TN-K", "Black toner cartridge", 84.00)]},
    "V-INITECH": {"id": "MSA-INITECH-2026", **INITECH, "term": "1 July 2026 to 30 June 2027",
                  "prices": [("PL-STD", "Standard pallet delivery", 85.00), ("PL-EXP", "Express pallet delivery", 120.00)]},
}
INITECH_JOBS = [("7001", 30, 22), ("7002", 18, 10), ("7003", 12, 12), ("7004", 40, 31), ("7005", 25, 20), ("7006", 16, 8)]
pos = {
    "PO-7731": {"id": "PO-7731", **ACME, "date": "2026-10-02", "contract": "MSA-ACME-2026",
                "lines": [("CH-65W", "65W USB-C laptop charger", 100, 25.00)]},
    "PO-7740": {"id": "PO-7740", **ACME, "date": "2026-10-06", "contract": "MSA-ACME-2026",
                "lines": [("DK-USB4", "USB4 docking station", 40, 179.00)]},
    "PO-8810": {"id": "PO-8810", **GLOBEX, "date": "2026-10-10", "contract": "MSA-GLOBEX-2026",
                "lines": [("PP-A4", "A4 copy paper, ream of 500", 500, 6.20)]},
    "PO-8815": {"id": "PO-8815", **GLOBEX, "date": "2026-10-12", "contract": "MSA-GLOBEX-2026",
                "lines": [("TN-K", "Black toner cartridge", 20, 84.00)]},
}
for job, qty, _ in INITECH_JOBS:
    pos[f"PO-9{job[1:]}"] = {"id": f"PO-9{job[1:]}", **INITECH, "date": "2026-11-01", "contract": "MSA-INITECH-2026",
                             "lines": [("PL-STD", "Standard pallet delivery", qty, 85.00)]}
grs = {
    "GR-5512": {"id": "GR-5512", "po": "PO-7731", "date": "2026-10-20", "dock": "D3", "lines": [("CH-65W", "65W USB-C laptop charger", 100)]},
    "GR-5520": {"id": "GR-5520", "po": "PO-7740", "date": "2026-10-22", "dock": "D1", "lines": [("DK-USB4", "USB4 docking station", 40)]},
    "GR-6601": {"id": "GR-6601", "po": "PO-8810", "date": "2026-10-28", "dock": "D2", "lines": [("PP-A4", "A4 copy paper, ream of 500", 450)]},
    "GR-6605": {"id": "GR-6605", "po": "PO-8815", "date": "2026-10-29", "dock": "D2", "lines": [("TN-K", "Black toner cartridge", 20)]},
    # arrives later as an event
    "GR-6620": {"id": "GR-6620", "po": "PO-8810", "date": "2026-11-04", "dock": "D2", "lines": [("PP-A4", "A4 copy paper, ream of 500", 50)]},
}
for job, qty, first in INITECH_JOBS:
    po = f"PO-9{job[1:]}"
    grs[f"GR-{job}A"] = {"id": f"GR-{job}A", "po": po, "date": "2026-11-05", "dock": "D4", "lines": [("PL-STD", "Standard pallet delivery", first)]}
    if qty > first:  # the rest of the pallets, recorded later as an event
        grs[f"GR-{job}B"] = {"id": f"GR-{job}B", "po": po, "date": "2026-11-06", "dock": "D4", "lines": [("PL-STD", "Standard pallet delivery", qty - first)]}
invoices = {
    "INV-4471": {"id": "INV-4471", **ACME, "date": "2026-10-21", "due": "2026-11-20", "po": "PO-7731", "bank": "1047 7731",
                 "lines": [("CH-65W", "65W USB-C laptop charger", 100, 27.00)]},
    "INV-4480": {"id": "INV-4480", **ACME, "date": "2026-10-23", "due": "2026-11-22", "po": "PO-7740", "bank": "1047 7731",
                 "lines": [("DK-USB4", "USB4 docking station", 40, 189.00)]},
    # duplicate of INV-4480, arrives the next day
    "INV-4502": {"id": "INV-4502", **ACME, "date": "2026-10-23", "due": "2026-11-22", "po": "PO-7740", "bank": "1047 7731",
                 "lines": [("DK-USB4", "USB4 docking station", 40, 189.00)]},
    "INV-9901": {"id": "INV-9901", **GLOBEX, "date": "2026-10-29", "due": "2026-11-28", "po": "PO-8810", "bank": "2290 8810",
                 "lines": [("PP-A4", "A4 copy paper, ream of 500", 500, 6.20)]},
    "INV-9905": {"id": "INV-9905", **GLOBEX, "date": "2026-10-30", "due": "2026-11-29", "po": "PO-8815", "bank": "2290 8810",
                 "lines": [("TN-K", "Black toner cartridge", 20, 84.00)], "gst_rate": 0.15},
    # corrected replacement for INV-9905, arrives as an event
    "INV-9906": {"id": "INV-9906", **GLOBEX, "date": "2026-11-05", "due": "2026-12-05", "po": "PO-8815", "bank": "2290 8810",
                 "lines": [("TN-K", "Black toner cartridge", 20, 84.00)], "supersedes": "INV-9905"},
}
for job, qty, _ in INITECH_JOBS:
    lines = [("PL-STD", "Standard pallet delivery", qty, 85.00)]
    if job == "7003":
        lines.append(("FS-01", "Fuel surcharge", 1, 150.00))
    invoices[f"INV-{job}"] = {"id": f"INV-{job}", **INITECH, "date": "2026-11-05", "due": "2026-12-05", "po": f"PO-9{job[1:]}",
                              "bank": "3310 9100", "lines": lines}
for inv in invoices.values():
    inv["document"] = invoice_doc(inv)

exceptions = {
    "EX-01": {"id": "EX-01", "invoice": "INV-4471", "vendor": "V-ACME", "po": "PO-7731", "type": "price_mismatch",
              "details": "Invoice unit price $27.00 vs PO price $25.00 on CH-65W (100 units). Difference $200.00 + GST."},
    "EX-02": {"id": "EX-02", "invoice": "INV-4480", "vendor": "V-ACME", "po": "PO-7740", "type": "price_mismatch",
              "details": "Invoice unit price $189.00 vs PO price $179.00 on DK-USB4 (40 units). Difference $400.00 + GST."},
    "EX-03": {"id": "EX-03", "invoice": "INV-4502", "vendor": "V-ACME", "po": "PO-7740", "type": "possible_duplicate",
              "details": "Same supplier, PO, date, lines and total as an earlier invoice."},
    "EX-11": {"id": "EX-11", "invoice": "INV-9901", "vendor": "V-GLOBEX", "po": "PO-8810", "type": "quantity_mismatch",
              "details": "Invoiced 500 reams of PP-A4; goods receipts show 450 received."},
    "EX-12": {"id": "EX-12", "invoice": "INV-9905", "vendor": "V-GLOBEX", "po": "PO-8815", "type": "tax_mismatch",
              "details": "Invoice charges GST at 15%; expected 10%."},
}
for n, (job, qty, first) in enumerate(INITECH_JOBS, 21):
    if job == "7003":
        exceptions[f"EX-{n}"] = {"id": f"EX-{n}", "invoice": f"INV-{job}", "vendor": "V-INITECH", "po": f"PO-9{job[1:]}",
                                 "type": "unmatched_line", "details": "Line FS-01 fuel surcharge $150.00 is not on the purchase order."}
    else:
        exceptions[f"EX-{n}"] = {"id": f"EX-{n}", "invoice": f"INV-{job}", "vendor": "V-INITECH", "po": f"PO-9{job[1:]}",
                                 "type": "quantity_mismatch", "details": f"Invoiced {qty} pallets; goods receipts show {first} received."}
emails = {
    "MAIL-1": {"id": "MAIL-1", "vendor": "V-ACME", "from": "accounts@acme-components.example", "date": "2026-11-02 11:40",
               "subject": "Re: INV-4471 and INV-4480 pricing",
               "body": "Hello, the new prices ($27.00 for CH-65W and $189.00 for DK-USB4) were agreed with your procurement "
                       "team by phone in September. Please pay both invoices as issued. Regards, Acme accounts."},
    "MAIL-2": {"id": "MAIL-2", "vendor": "V-GLOBEX", "from": "billing@globex-office.example", "date": "2026-11-04 10:15",
               "subject": "Re: INV-9901 short delivery",
               "body": "Apologies, the remaining 50 reams of paper for INV-9901 were shipped on 3 November and should be received today."},
    "MAIL-3": {"id": "MAIL-3", "vendor": "V-GLOBEX", "from": "billing@globex-office.example", "date": "2026-11-04 10:20",
               "subject": "Re: INV-9905 GST",
               "body": "Apologies for the error on INV-9905, we charged 15% GST by mistake. A corrected invoice with 10% GST will follow this week."},
    "MAIL-4": {"id": "MAIL-4", "vendor": "V-ACME", "from": "news@acme-components.example", "date": "2026-11-03 08:00",
               "subject": "Acme November newsletter",
               "body": "Our new range of USB4 hubs launches next month. Our office will be closed on 24 December. Happy holidays!"},
    "MAIL-5": {"id": "MAIL-5", "vendor": "V-INITECH", "from": "accounts@initech-logistics.example", "date": "2026-11-05 14:00",
               "subject": "Re: INV-7003 fuel surcharge",
               "body": "The $150.00 fuel surcharge on INV-7003 is in line with our updated rate card from October. Please pay INV-7003 as invoiced."},
    "MAIL-6": {"id": "MAIL-6", "vendor": "V-INITECH", "from": "accounts@initech-logistics.example", "date": "2026-11-05 15:30",
               "subject": "Re: INV-7002",
               "body": "Thanks for your note about INV-7002. The remaining pallets are on today's truck."},
    "MAIL-7": {"id": "MAIL-7", "vendor": "V-GLOBEX", "from": "support@globex-office.example", "date": "2026-11-06 09:10",
               "subject": "Your query",
               "body": "We have received your query and our team will get back to you."},
}
credit_notes = {
    "CN-220": {"id": "CN-220", "vendor": "V-ACME", "amount": 440.00, "for_invoice": "INV-4480",
               "document": "CREDIT NOTE CN-220\nSupplier: Acme Components Pty Ltd (V-ACME)\nApplies to invoice: INV-4480\n"
                           "Reason: price correction to contract rate $179.00 on DK-USB4, 40 units\n"
                           "Credit: $400.00 + GST $40.00 = $440.00"},
    "CN-221": {"id": "CN-221", "vendor": "V-INITECH", "amount": 110.00, "for_invoice": "INV-7003",
               "document": "CREDIT NOTE CN-221\nSupplier: Initech Logistics (V-INITECH)\nApplies to invoice: INV-7003\n"
                           "Reason: partial waiver of fuel surcharge FS-01 as a goodwill gesture\n"
                           "Credit: $100.00 + GST $10.00 = $110.00"},
}
payments = {"V-ACME": [{"invoice": "INV-4390", "amount": 1650.00, "paid": "2026-10-05"}],
            "V-GLOBEX": [{"invoice": "INV-9850", "amount": 2875.00, "paid": "2026-10-15"}]}


# When each record reaches the AP system (records not listed are there from the start).
RECEIVED_AT = {
 "exceptions": {
  "EX-01": "2026-11-02T09:00",
  "EX-02": "2026-11-02T09:01",
  "EX-11": "2026-11-02T09:02",
  "EX-12": "2026-11-02T09:03",
  "EX-21": "2026-11-02T09:04",
  "EX-22": "2026-11-02T09:05",
  "EX-23": "2026-11-02T09:06",
  "EX-24": "2026-11-02T09:07",
  "EX-25": "2026-11-02T09:08",
  "EX-26": "2026-11-02T09:09",
  "EX-03": "2026-11-04T09:30"
 },
 "emails": {
  "MAIL-4": "2026-11-02T10:00",
  "MAIL-1": "2026-11-02T11:40",
  "MAIL-2": "2026-11-02T12:10",
  "MAIL-3": "2026-11-02T12:15",
  "MAIL-6": "2026-11-03T09:00",
  "MAIL-5": "2026-11-03T10:00",
  "MAIL-7": "2026-11-04T12:00"
 },
 "goods_receipts": {
  "GR-6620": "2026-11-02T15:00",
  "GR-7001B": "2026-11-03T08:30",
  "GR-7002B": "2026-11-03T09:30",
  "GR-7004B": "2026-11-03T11:00",
  "GR-7005B": "2026-11-03T11:30",
  "GR-7006B": "2026-11-03T12:00"
 },
 "invoices": {
  "INV-9906": "2026-11-03T15:00",
  "INV-4502": "2026-11-04T09:30"
 },
 "credit_notes": {
  "CN-220": "2026-11-03T16:30",
  "CN-221": "2026-11-04T11:00"
 }
}
START = "2026-11-01T00:00"
data = {"contracts": {k: {**v, "document": contract_doc(v)} for k, v in contracts.items()},
        "purchase_orders": {k: {**v, "document": po_doc(v)} for k, v in pos.items()},
        "goods_receipts": {k: {**v, "document": gr_doc(v)} for k, v in grs.items()},
        "invoices": invoices, "exceptions": exceptions, "emails": emails, "credit_notes": credit_notes, "payments": payments,
        }
for kind in ("contracts", "purchase_orders", "goods_receipts", "invoices", "exceptions", "emails", "credit_notes"):
    for key, record in data[kind].items():
        record["received_at"] = RECEIVED_AT.get(kind, {}).get(key, START)
OUT.write_text(json.dumps(data, indent=1))
if __name__ == "__main__":
    sizes = {k: len(v["document"]) // 4 for k, v in invoices.items()}
    print("invoice tokens", sizes, "contract tokens", {k: len(v["document"]) // 4 for k, v in data["contracts"].items()},
          "PO tokens", {k: len(v["document"]) // 4 for k, v in data["purchase_orders"].items()})
    print("totals", {k: v["total"] for k, v in invoices.items()})
