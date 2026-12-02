"""Reads real-world courier failed-delivery reports.

Courier exports are messy: different column names, extra columns, semicolons or tabs,
Excel's Windows encoding, shouting capitals, Roman Urdu reasons, blank and duplicate rows.
This module accepts all of that, maps each row's courier wording onto the three statuses
the agent understands, imports the usable rows and explains every row it skips.
"""
import csv
import io
import re

import agent

REFUSED, ADDRESS, UNAVAILABLE = "Customer refused", "Address incomplete", "Customer unavailable"
MAX_SKIPPED_REPORTED = 25

# Normalised header (lowercase letters and digits only) -> field.
HEADERS = {
    "tracking": {"trackingref", "tracking", "trackingno", "trackingnumber", "trackingid", "trackingcode", "cn", "cnno",
                 "cnnumber", "consignment", "consignmentno", "consignmentnumber", "awb", "awbno", "awbnumber",
                 "bookingno", "parcelid", "shipmentid", "shipmentno", "trackingnumbercn"},
    "status": {"courierstatus", "status", "deliverystatus", "shipmentstatus", "laststatus", "currentstatus",
               "trackingstatus", "parcelstatus"},
    "reason": {"reason", "undeliveredreason", "failurereason", "ndrreason", "returnreason", "attemptreason",
               "deliveryremarks", "courierremarks", "riderremarks", "remarks", "statusreason", "ndr"},
    "note": {"sellernote", "note", "notes", "sellerremarks", "sellercomments", "comments", "comment",
             "internalnote", "ournote", "sellernotes"},
}

# Courier and buyer wording -> status. Checked in this order; first match wins.
PATTERNS = [
    (REFUSED, re.compile(
        r"refus|reject|declin|denied|not\s+accept|didn'?t\s+accept|did\s+not\s+accept|cancel"
        r"|inkar|nahi\s+liya|nahin\s+liya|lene\s+se\s+(?:inkar|mana)|mana\s+kar|wapas\s+kar\s+do"
        r"|انکار|منسوخ", re.I)),
    (ADDRESS, re.compile(
        r"address|addr\b|incomplete|incorrect|wrong\s+(?:area|location|city)|location|house\s+not\s+found"
        r"|not\s+locat|could\s+not\s+find|couldn'?t\s+find|untraceable|out\s+of\s+(?:delivery\s+)?(?:zone|area)"
        r"|landmark|pata|ghar\s+nahi\s+mila|makan|پتہ|پتا", re.I)),
    (UNAVAILABLE, re.compile(
        r"unavailable|not\s+avail|absent|not\s+at\s+home|not\s+home|nobody|no\s+one|no\s+response"
        r"|no\s+answer|not\s+respond|not\s+pick|not\s+attend|unreachable|not\s+reachable|switch(?:ed)?\s+off"
        r"|phone\s+(?:off|band|bnd|busy)|mobile\s+off|door\s+locked|locked|closed|call\s+not|did\s+not\s+answer"
        r"|ghar\s+par\s+nahi|ghar\s+pe\s+nahi|ghar\s+nahi|phone\s+nahi|dastiyab\s+nahi"
        r"|(?:customer|consignee|cnee|buyer)\s+(?:na|nahi|nahin)\s+mil|reschedul|next\s+(?:day|week)|later\s+date"
        r"|deliver\s+(?:later|tomorrow|on\s+\w+day)|future\s+delivery|asked\s+to\s+(?:deliver|come)|موجود\s+نہیں|دستیاب\s+نہیں", re.I)),
]
RETURNED = re.compile(r"\brto\b|return(?:ed)?\s+to\s+(?:origin|shipper|sender)|returned\b|return\s+in\s+process", re.I)
IN_PROGRESS = re.compile(r"out\s+for\s+delivery|in\s+transit|dispatched|booked|arrived\s+at|at\s+(?:the\s+)?(?:hub|warehouse|facility)", re.I)
GENERIC = re.compile(r"^\W*(?:undelivered|not\s+delivered|failed|delivery\s+failed|attempted|pending|ndr|n/?a|-|)\W*$", re.I)


class ReportError(ValueError):
    pass


def classify(text):
    """Map courier wording to one of the three statuses.

    Returns (status, kind, message): kind is "ok", or why it can't be imported:
    "empty", "delivered", "in_progress", "returned", "generic" (e.g. "Undelivered" with no reason) or "unknown".
    """
    t = " ".join(str(text or "").split())
    q = "\u201c" + t[:40] + "\u201d"
    if not t:
        return None, "empty", "no status or reason"
    for status, pattern in PATTERNS:
        if pattern.search(t):
            return status, "ok", None
    if agent.delivery_status(t) == "delivered":
        return None, "delivered", f"{q} is a delivered parcel, not a failed delivery"
    if IN_PROGRESS.search(t):
        return None, "in_progress", f"{q} is still on its way, not a failed delivery yet"
    if RETURNED.search(t):
        return None, "returned", f"{q} is already being returned and gives no failure reason"
    if GENERIC.match(t):
        return None, "generic", f"{q} does not say why the delivery failed"
    return None, "unknown", f"status {q} is not recognised"


def _decode(payload):
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return bytes(payload).decode(enc)
        except UnicodeDecodeError:
            continue
    raise ReportError("Save the CSV as UTF-8.")


def _norm(header):
    return re.sub(r"[^a-z0-9]", "", str(header or "").lower())


def _columns(header_row):
    cols = {}
    for i, h in enumerate(header_row):
        key = _norm(h)
        for field, names in HEADERS.items():
            if key in names and field not in cols:
                cols[field] = i
    return cols


def parse_report(payload):
    """Returns (rows, skipped) where rows are (tracking_ref, status, note, line, raw_status)
    and skipped are {"line", "reason"}. Raises ReportError when nothing usable is found."""
    text = _decode(payload)
    lines = [ln for ln in text.splitlines() if ln.strip().strip(",;\t")]
    if not lines:
        raise ReportError("The CSV is empty.")
    sample = "\n".join(lines[:10])
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text, newline=""), dialect)
    try:
        all_rows = list(reader)
    except csv.Error as exc:
        raise ReportError(f"The CSV could not be read: {exc}") from exc

    # The header is the first row that names a tracking column (some exports have a title row first).
    header_at, cols = None, {}
    for i, row in enumerate(all_rows[:5]):
        cols = _columns(row)
        if "tracking" in cols:
            header_at = i
            break
    if header_at is None or not ({"status", "reason"} & cols.keys()):
        raise ReportError("Couldn't find the columns. The report needs a tracking number column "
                          "(e.g. tracking_ref, Tracking No, CN #, AWB) and a status or reason column "
                          "(e.g. courier_status, Status, Reason, Remarks).")

    rows, skipped, seen = [], [], set()
    for offset, row in enumerate(all_rows[header_at + 1:], start=header_at + 2):
        cell = lambda f: " ".join(row[cols[f]].split()) if f in cols and cols[f] < len(row) else ""
        if not any(c.strip() for c in row):
            continue
        ref = cell("tracking").strip("'\"#")
        if not ref:
            skipped.append({"line": offset, "reason": "no tracking number"})
            continue
        if len(ref) > 80:
            skipped.append({"line": offset, "reason": "tracking number is too long"})
            continue
        raw_status, raw_reason = cell("status"), cell("reason")
        status, kind, why = classify(raw_status)
        # A delivered or returned parcel is skipped whatever the reason column says; a vague
        # status ("Undelivered") or a missing one falls back to the reason column.
        if status is None and kind in ("empty", "generic", "in_progress", "unknown") and raw_reason:
            status, kind2, why2 = classify(raw_reason)
            if kind in ("empty", "generic", "in_progress") or kind2 != "unknown":
                why = why2
        if status is None:
            skipped.append({"line": offset, "reason": why})
            continue
        key = ref.upper()
        if key in seen:
            skipped.append({"line": offset, "reason": f"{ref} appears earlier in the file"})
            continue
        seen.add(key)
        raw = " · ".join(x for x in (raw_status, raw_reason) if x)
        rows.append((ref, status, cell("note")[:500], offset, raw[:120]))

    if not rows:
        detail = "; ".join(f"line {s['line']}: {s['reason']}" for s in skipped[:5])
        raise ReportError("No failed deliveries could be imported" + (f" ({detail})." if detail else "."))
    return rows, skipped
