"""Messy courier reports: column variants, encodings, separators, wording, bad rows."""
from pathlib import Path

import pytest

import importer
from importer import ADDRESS, REFUSED, UNAVAILABLE

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.mark.parametrize("text,expected", [
    ("Customer refused", REFUSED), ("CNEE REFUSED", REFUSED), ("Refused by consignee", REFUSED),
    ("Consignee refused to pay COD", REFUSED), ("Customer cancelled order", REFUSED),
    ("customer ne parcel lene se inkar kar diya", REFUSED), ("خریدار نے انکار کر دیا", REFUSED),
    ("Address incomplete", ADDRESS), ("Incomplete Address", ADDRESS), ("Incorrect address - house not found", ADDRESS),
    ("ghar ka pata nahi mila", ADDRESS), ("Out of delivery zone", ADDRESS),
    ("Customer unavailable", UNAVAILABLE), ("Consignee not available", UNAVAILABLE), ("phone band hai", UNAVAILABLE),
    ("Phone switched off", UNAVAILABLE), ("Door locked", UNAVAILABLE), ("Call not attended", UNAVAILABLE),
    ("Customer not responding to calls", UNAVAILABLE), ("rider: customer na mila", UNAVAILABLE),
    ("Customer asked to deliver next week", UNAVAILABLE),
])
def test_status_wording(text, expected):
    assert importer.classify(text)[:2] == (expected, "ok")


@pytest.mark.parametrize("text,kind", [
    ("Delivered", "delivered"), ("DELIVERED", "delivered"), ("RTO", "returned"), ("Returned to shipper", "returned"),
    ("Out for delivery", "in_progress"), ("In transit", "in_progress"), ("Undelivered", "generic"), ("N/A", "generic"),
    ("", "empty"), ("Hold for inspection", "unknown"),
])
def test_unusable_statuses(text, kind):
    status, got, message = importer.classify(text)
    assert status is None and got == kind and message


def parse(text, encoding="utf-8"):
    return importer.parse_report(text.encode(encoding))


def test_canonical_format_still_works():
    rows, skipped = parse("tracking_ref,courier_status,seller_note\nA-1,Customer refused,note\n")
    assert rows == [("A-1", REFUSED, "note", 2, "Customer refused")] and skipped == []


@pytest.mark.parametrize("header", ["Tracking No.,Status", "CN #,Delivery Status", "AWB,Reason", "tracking id,remarks"])
def test_column_name_variants(header):
    rows, _ = parse(f"{header}\nX-1,Refused\n")
    assert rows[0][:2] == ("X-1", REFUSED)


@pytest.mark.parametrize("sep", [",", ";", "\t", "|"])
def test_separators(sep):
    rows, _ = parse(f"AWB{sep}Status{sep}Notes\nX-1{sep}Door locked{sep}call first\n")
    assert rows[0][:3] == ("X-1", UNAVAILABLE, "call first")


def test_excel_windows_encoding():
    rows, _ = parse("CN #,Status,Notes\nX-1,Refused,COD Rs. 3,450 – first order\n".replace("3,450", "3450"), "cp1252")
    assert rows[0][2] == "COD Rs. 3450 – first order"


def test_title_row_before_header_and_extra_columns():
    rows, _ = parse("Weekly report,,\nSr,Tracking No,Delivery Status,City,COD\n1,X-1,Refused,Lahore,999\n")
    assert rows[0][:2] == ("X-1", REFUSED)


def test_vague_status_falls_back_to_reason():
    rows, skipped = parse("CN,Status,Reason\nX-1,Undelivered,Phone switched off\nX-2,Undelivered,\nX-3,Delivered,Customer refused\n")
    assert [r[:2] for r in rows] == [("X-1", UNAVAILABLE)]
    assert [s["line"] for s in skipped] == [3, 4]
    assert "does not say why" in skipped[0]["reason"] and "delivered parcel" in skipped[1]["reason"]


def test_bad_rows_are_skipped_not_fatal():
    rows, skipped = parse("AWB,Status\nX-1,Refused\n,Refused\nX-1,Refused\nX-2,Delivered\n\n,,\nX-3,Hold\n")
    assert [r[0] for r in rows] == ["X-1"]
    assert [(s["line"], s["reason"].split()[0]) for s in skipped] == [(3, "no"), (4, "X-1"), (5, "“Delivered”"), (8, "status")]


def test_whitespace_and_long_notes():
    rows, _ = parse('AWB,Status,Notes\n  X-1  ,  refused  ,"  lots   of    space  "\nX-2,Refused,' + "n" * 900 + "\n")
    assert rows[0][0] == "X-1" and rows[0][2] == "lots of space" and len(rows[1][2]) == 500


@pytest.mark.parametrize("text,message", [
    ("", "empty"), ("name,city\nAli,Lahore\n", "Couldn't find the columns"), ("AWB,Notes\nX-1,hi\n", "Couldn't find the columns"),
    ("AWB,Status\nX-1,Delivered\nX-2,RTO\n", "No failed deliveries"),
])
def test_unusable_files(text, message):
    with pytest.raises(importer.ReportError, match=message):
        parse(text)


EXPECTED = {  # sample -> (imported, skipped)
    "karachi-weekly-report": (5, 3), "lahore-ndr-export": (5, 1), "islamabad-whatsapp-orders": (4, 1),
    "multan-excel-export": (4, 2), "rawalpindi-portal-tab": (5, 1),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_sample_reports(name):
    rows, skipped = importer.parse_report((SAMPLES / f"{name}.csv").read_bytes())
    assert (len(rows), len(skipped)) == EXPECTED[name]
    assert all(r[1] in (REFUSED, ADDRESS, UNAVAILABLE) for r in rows)
