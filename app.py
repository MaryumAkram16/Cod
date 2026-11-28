import csv
import io
import os
import sqlite3
from contextlib import closing, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
MAX_UPLOAD = 64 * 1024
FIELDS = {"tracking_ref", "courier_status", "seller_note"}
STATUSES = {"customer refused", "address incomplete", "customer unavailable"}


def connect():
    db = sqlite3.connect(os.environ.get("COD_RESOLVE_DB", ROOT / "cases.sqlite3"))
    db.row_factory = sqlite3.Row
    return db


@asynccontextmanager
async def lifespan(app):
    with closing(connect()) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS cases (
                id INTEGER PRIMARY KEY,
                tracking_ref TEXT NOT NULL,
                courier_status TEXT NOT NULL,
                seller_note TEXT NOT NULL,
                source_row INTEGER NOT NULL,
                UNIQUE (tracking_ref, courier_status, seller_note)
            );
            CREATE TABLE IF NOT EXISTS approvals (
                case_id INTEGER PRIMARY KEY REFERENCES cases(id),
                message TEXT NOT NULL,
                approved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
    yield


app = FastAPI(title="COD Resolve", lifespan=lifespan)


def parse_upload(payload):
    try:
        reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
        if not reader.fieldnames or len(reader.fieldnames) != len(FIELDS) or set(reader.fieldnames) != FIELDS:
            raise ValueError("CSV columns must be tracking_ref, courier_status, seller_note.")
        rows = []
        for record in reader:
            line = reader.line_num
            if None in record or None in record.values():
                raise ValueError(f"CSV line {line} has the wrong number of fields.")
            ref = record["tracking_ref"].strip()
            status = record["courier_status"].strip()
            note = record["seller_note"].strip()
            if not ref or len(ref) > 80 or len(note) > 500 or status.lower() not in STATUSES:
                raise ValueError(f"Line {line} needs a tracking reference, supported status, and a note of at most 500 characters.")
            rows.append((ref, status, note, line))
        if not rows:
            raise ValueError("The CSV needs at least one case.")
        return rows
    except UnicodeDecodeError as exc:
        raise HTTPException(422, "Save the CSV as UTF-8.") from exc
    except (ValueError, csv.Error) as exc:
        raise HTTPException(422, str(exc)) from exc


def recommendation(status, note):
    if status.lower() == "address incomplete":
        return {
            "action": "Confirm delivery address",
            "reason": "The courier marked the address incomplete. Ask the buyer for the missing details before a retry.",
            "draft": "Hi! The courier needs more address details. Could you confirm the full delivery address and a nearby landmark?",
        }
    if status.lower() == "customer refused" and note:
        return {
            "action": "Review the seller note and confirm buyer intent",
            "reason": "The courier marked the parcel refused. The seller note may add context. Confirm the buyer’s intent before closing the case.",
            "draft": "Hi! The courier marked your parcel as refused. Could you confirm whether you still want the order and when you’re available?",
        }
    return {
        "action": "Confirm whether the buyer wants a retry",
        "reason": f"The courier status is “{status}”. Ask the buyer to confirm before requesting another attempt.",
        "draft": "Hi! Your delivery was unsuccessful. Would you still like the order? Please let us know when you’re available.",
    }


@app.get("/")
def home():
    return FileResponse(ROOT / "index.html")


@app.get("/sample.csv")
def sample():
    return FileResponse(ROOT / "sample.csv", filename="sample.csv")


@app.post("/api/imports")
async def import_csv(request: Request):
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_UPLOAD:
            raise HTTPException(413, "Use a CSV of 64 KB or less.")
        payload.extend(chunk)
    rows = parse_upload(payload)
    with closing(connect()) as db, db:
        cursor = db.executemany(
            """INSERT INTO cases (tracking_ref, courier_status, seller_note, source_row)
               VALUES (?, ?, ?, ?) ON CONFLICT (tracking_ref, courier_status, seller_note) DO NOTHING""",
            rows,
        )
        return {"imported": cursor.rowcount, "duplicates": len(rows) - cursor.rowcount}


@app.get("/api/cases")
def list_cases():
    with closing(connect()) as db:
        rows = db.execute("""
            SELECT cases.*, approvals.message, approvals.approved_at
            FROM cases LEFT JOIN approvals ON approvals.case_id = cases.id
            ORDER BY approvals.case_id IS NOT NULL, cases.id
        """).fetchall()
    return [
        dict(row) | {"recommendation": recommendation(row["courier_status"], row["seller_note"])}
        for row in rows
    ]


class Approval(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@app.post("/api/cases/{case_id}/approve")
def approve(case_id: int, approval: Approval):
    message = approval.message.strip()
    if not message:
        raise HTTPException(422, "Enter a follow-up message.")
    with closing(connect()) as db, db:
        cursor = db.execute(
            """INSERT INTO approvals (case_id, message)
               SELECT id, ? FROM cases WHERE id = ?
               ON CONFLICT (case_id) DO NOTHING""",
            (message, case_id),
        )
        if not cursor.rowcount:
            existing = db.execute("SELECT message FROM approvals WHERE case_id = ?", (case_id,)).fetchone()
            if existing is None:
                raise HTTPException(404, "Case not found.")
            if existing["message"] != message:
                raise HTTPException(409, "This case already has a saved approval.")
    return {"approved": True}


@app.get("/api/export")
def export():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["tracking_ref", "courier_status", "approved_message", "approved_at"])
    with closing(connect()) as db:
        rows = db.execute("""
            SELECT tracking_ref, courier_status, message, approved_at
            FROM cases JOIN approvals ON approvals.case_id = cases.id
            ORDER BY cases.id
        """)
        for row in rows:
            writer.writerow(["'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value for value in row])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="approved-follow-ups.csv"'},
    )
