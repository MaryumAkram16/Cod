import csv
import io
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

import agent

ROOT = Path(__file__).resolve().parent
MAX_UPLOAD = 64 * 1024
FIELDS = {"tracking_ref", "courier_status", "seller_note"}
STATUSES = {"customer refused", "address incomplete", "customer unavailable"}


DEFAULT_DB = "/tmp/cases.sqlite3" if os.environ.get("VERCEL") else ROOT / "cases.sqlite3"


def connect():
    db = sqlite3.connect(os.environ.get("COD_RESOLVE_DB", DEFAULT_DB))
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


SCHEMA = """
            CREATE TABLE IF NOT EXISTS cases (
                id INTEGER PRIMARY KEY,
                tracking_ref TEXT NOT NULL,
                courier_status TEXT NOT NULL,
                seller_note TEXT NOT NULL,
                source_row INTEGER NOT NULL,
                UNIQUE (tracking_ref, courier_status, seller_note)
            );
            CREATE TABLE IF NOT EXISTS case_state (
                case_id INTEGER PRIMARY KEY REFERENCES cases(id),
                stage TEXT NOT NULL DEFAULT 'new',
                follow_up_at TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                reminders INTEGER NOT NULL DEFAULT 0,
                last_action_event INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                case_id INTEGER NOT NULL REFERENCES cases(id),
                kind TEXT NOT NULL,
                text TEXT NOT NULL,
                at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS plans (
                case_id INTEGER PRIMARY KEY REFERENCES cases(id),
                result TEXT NOT NULL,
                basis_event INTEGER NOT NULL,
                planned_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY,
                case_id INTEGER NOT NULL REFERENCES cases(id),
                next_step TEXT NOT NULL,
                stage_after TEXT NOT NULL,
                buyer_message TEXT NOT NULL,
                courier_message TEXT NOT NULL,
                approved_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


app = FastAPI(title="COD Resolve")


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


FMT = "%Y-%m-%d %H:%M:%S"


def now(db):
    row = db.execute("SELECT value FROM settings WHERE key = 'clock_offset_hours'").fetchone()
    offset = float(row["value"]) if row else 0.0
    return (datetime.now(timezone.utc) + timedelta(hours=offset)).strftime(FMT)


def add_event(db, case_id, kind, text):
    return db.execute("INSERT INTO events (case_id, kind, text, at) VALUES (?, ?, ?, ?)",
                      (case_id, kind, text, now(db))).lastrowid


def case_context(db, row):
    """Everything the agent and the UI need to know about one case."""
    st = db.execute("SELECT * FROM case_state WHERE case_id = ?", (row["id"],)).fetchone()
    st = dict(st) if st else {"stage": "new", "follow_up_at": None, "attempts": 0, "reminders": 0, "last_action_event": 0}
    events = [dict(e) for e in db.execute("SELECT id, kind, text, at FROM events WHERE case_id = ? ORDER BY id", (row["id"],))]
    current = now(db)
    new_reply = any(e["kind"] in ("buyer_reply", "courier_update") and e["id"] > st["last_action_event"] for e in events)
    due = bool(st["follow_up_at"]) and current >= st["follow_up_at"]
    closed = st["stage"] in ("resolved", "returned")
    return {
        "id": row["id"], "tracking_ref": row["tracking_ref"], "courier_status": row["courier_status"],
        "seller_note": row["seller_note"], "source_row": row["source_row"],
        "stage": st["stage"], "stage_label": agent.STAGES[st["stage"]],
        "follow_up_at": st["follow_up_at"], "follow_up_due": due and not closed,
        "attempts": st["attempts"], "reminders": st["reminders"],
        "new_reply": new_reply, "events": events, "now": current,
        "needs_action": not closed and (st["stage"] == "new" or new_reply or due),
        "last_event": events[-1]["id"] if events else 0,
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
    imported = 0
    with closing(connect()) as db, db:
        for ref, status, note, line in rows:
            cur = db.execute(
                """INSERT INTO cases (tracking_ref, courier_status, seller_note, source_row)
                   VALUES (?, ?, ?, ?) ON CONFLICT (tracking_ref, courier_status, seller_note) DO NOTHING""",
                (ref, status, note, line))
            if cur.rowcount:
                imported += 1
                add_event(db, cur.lastrowid, "imported", f"Imported from courier report (line {line}): {status}")
    return {"imported": imported, "duplicates": len(rows) - imported}


@app.get("/api/cases")
def list_cases():
    with closing(connect()) as db:
        out = []
        for row in db.execute("SELECT * FROM cases ORDER BY id").fetchall():
            ctx = case_context(db, row)
            plan = db.execute("SELECT result, basis_event, planned_at FROM plans WHERE case_id = ?", (row["id"],)).fetchone()
            ctx["plan"] = json.loads(plan["result"]) | {"planned_at": plan["planned_at"]} if plan and plan["basis_event"] == ctx["last_event"] else None
            out.append(ctx)
    rank = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda c: (not c["needs_action"], c["stage"] in ("resolved", "returned"),
                            rank.get((c["plan"] or {}).get("priority"), 1), c["id"]))
    return out


def load_case(db, case_id):
    row = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Case not found.")
    return row


@app.post("/api/cases/{case_id}/analyze")
def analyze_case(case_id: int):
    with closing(connect()) as db:
        ctx = case_context(db, load_case(db, case_id))
    plan = agent.analyze(ctx)
    with closing(connect()) as db, db:
        db.execute(
            """INSERT INTO plans (case_id, result, basis_event, planned_at) VALUES (?, ?, ?, ?)
               ON CONFLICT (case_id) DO UPDATE SET result = excluded.result,
               basis_event = excluded.basis_event, planned_at = excluded.planned_at""",
            (case_id, json.dumps(plan, ensure_ascii=False), ctx["last_event"], now(db)))
    return plan


class Approval(BaseModel):
    buyer_message: str = Field(default="", max_length=2000)
    courier_message: str = Field(default="", max_length=2000)


@app.post("/api/cases/{case_id}/approve")
def approve(case_id: int, body: Approval):
    with closing(connect()) as db, db:
        ctx = case_context(db, load_case(db, case_id))
        row = db.execute("SELECT result, basis_event FROM plans WHERE case_id = ?", (case_id,)).fetchone()
        if row is None or row["basis_event"] != ctx["last_event"]:
            raise HTTPException(409, "The case changed since the agent planned. Run the agent again.")
        plan = json.loads(row["result"])
        if plan.get("next_step") in (None, "wait", "none"):
            raise HTTPException(409, "There is nothing to approve. The agent suggests waiting.")
        buyer, courier = body.buyer_message.strip(), body.courier_message.strip()
        if plan.get("draft") and not buyer:
            raise HTTPException(422, "Enter the buyer message.")
        if plan.get("courier_draft") and not courier:
            raise HTTPException(422, "Enter the courier message.")
        stage = plan["stage_after"]
        attempts = ctx["attempts"] + (1 if plan["next_step"] == "request_reattempt" else 0)
        reminders = ctx["reminders"] + 1 if plan["next_step"] == "send_reminder" else (0 if stage != ctx["stage"] else ctx["reminders"])
        hours = plan.get("follow_up_hours") or 0
        current = now(db)
        follow = (datetime.strptime(current, FMT) + timedelta(hours=hours)).strftime(FMT) if hours else None
        text = f"Approved: {plan['action']} → {agent.STAGES[stage]}"
        if buyer:
            text += f" · To buyer: {buyer}"
        if courier:
            text += f" · To courier: {courier}"
        event_id = add_event(db, case_id, "action", text)
        db.execute(
            """INSERT INTO case_state (case_id, stage, follow_up_at, attempts, reminders, last_action_event)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (case_id) DO UPDATE SET stage = excluded.stage,
               follow_up_at = excluded.follow_up_at, attempts = excluded.attempts,
               reminders = excluded.reminders, last_action_event = excluded.last_action_event""",
            (case_id, stage, follow, attempts, reminders, event_id))
        db.execute("""INSERT INTO actions (case_id, next_step, stage_after, buyer_message, courier_message, approved_at)
                      VALUES (?, ?, ?, ?, ?, ?)""", (case_id, plan["next_step"], stage, buyer, courier, current))
        db.execute("DELETE FROM plans WHERE case_id = ?", (case_id,))
    return {"approved": True, "stage": stage, "follow_up_at": follow}


class Update(BaseModel):
    kind: Literal["buyer_reply", "courier_update"]
    text: str = Field(min_length=1, max_length=500)


@app.post("/api/cases/{case_id}/events")
def log_update(case_id: int, body: Update):
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Enter the reply text.")
    with closing(connect()) as db, db:
        ctx = case_context(db, load_case(db, case_id))
        if ctx["stage"] in ("resolved", "returned"):
            raise HTTPException(409, "This case is closed.")
        add_event(db, case_id, body.kind, text)
        db.execute("DELETE FROM plans WHERE case_id = ?", (case_id,))
    return {"logged": True}


class Clock(BaseModel):
    hours: float = Field(gt=0, le=168)


@app.post("/api/clock")
def advance_clock(body: Clock):
    with closing(connect()) as db, db:
        row = db.execute("SELECT value FROM settings WHERE key = 'clock_offset_hours'").fetchone()
        offset = (float(row["value"]) if row else 0.0) + body.hours
        db.execute("INSERT INTO settings (key, value) VALUES ('clock_offset_hours', ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (str(offset),))
        return {"offset_hours": offset, "now": now(db)}


@app.post("/api/reset")
def reset():
    with closing(connect()) as db, db:
        for table in ("plans", "actions", "events", "case_state", "settings", "cases"):
            db.execute(f"DELETE FROM {table}")
    return {"reset": True}


@app.get("/api/agent")
def agent_status(check: bool = False):
    out = {"enabled": agent.enabled(), "model": agent._working["model"] or agent.MODEL, "policy": agent.POLICY}
    if check and agent.enabled():
        out["available_flash_models"] = agent.discover_models()
    return out


@app.get("/api/agent/selftest")
def agent_selftest(model: str | None = None, reply: str | None = None):
    """Runs the agent on a synthetic case without saving anything. ?reply= simulates a buyer reply."""
    events = [{"id": 1, "kind": "imported", "text": "Imported from courier report (line 2): Customer refused", "at": "2026-11-28 09:00:00"}]
    stage = "new"
    if reply:
        stage = "awaiting_buyer"
        events += [{"id": 2, "kind": "action", "text": "Approved: Ask the buyer and query the courier → Waiting for buyer", "at": "2026-11-28 10:00:00"},
                   {"id": 3, "kind": "buyer_reply", "text": reply[:300], "at": "2026-11-28 14:00:00"}]
    ctx = {"id": 0, "tracking_ref": "DEMO-1001", "courier_status": "Customer refused",
           "seller_note": "Buyer asked for delivery on Friday.", "stage": stage, "follow_up_at": None,
           "follow_up_due": False, "attempts": 0, "reminders": 0, "new_reply": bool(reply),
           "events": events, "now": "2026-11-28 15:00:00"}
    return agent.analyze(ctx, only=model)


@app.get("/api/export")
def export():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["tracking_ref", "courier_status", "action", "stage_after", "buyer_message", "courier_message", "approved_at"])
    with closing(connect()) as db:
        rows = db.execute("""
            SELECT tracking_ref, courier_status, next_step, stage_after, buyer_message, courier_message, approved_at
            FROM actions JOIN cases ON cases.id = actions.case_id ORDER BY actions.id
        """)
        for row in rows:
            row = list(row)
            row[2] = agent.NEXT_STEPS.get(row[2], (row[2],))[0]
            row[3] = agent.STAGES.get(row[3], row[3])
            writer.writerow(["'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v for v in row])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="approved-actions.csv"'},
    )
