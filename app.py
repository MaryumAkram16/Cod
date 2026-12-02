import csv
import hmac
import io
import json
import os
import random
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

import accounts
import agent
import importer
from db import StorageNotConfigured, connect

ROOT = Path(__file__).resolve().parent
MAX_UPLOAD = 64 * 1024


COOKIE = "cod_session"
# Demo helpers (+24h clock, reset, demo data) are off unless COD_RESOLVE_DEMO=1.
def _flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


DEMO = _flag("COD_RESOLVE_DEMO")
# Self-service sign-up is off unless COD_RESOLVE_SIGNUP=1. With COD_RESOLVE_SIGNUP_CODE set,
# new accounts also need that invite code (e.g. one shared with buildathon judges).
SIGNUP = _flag("COD_RESOLVE_SIGNUP")
SIGNUP_CODE = os.environ.get("COD_RESOLVE_SIGNUP_CODE", "").strip()


app = FastAPI(title="COD Resolve")


@app.exception_handler(StorageNotConfigured)
def storage_not_configured(_request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.middleware("http")
async def same_origin_writes(request: Request, call_next):
    """Reject cross-site writes (CSRF). Browsers send Origin on every POST."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "Cross-site request blocked."}, status_code=403)
    return await call_next(request)


def current_seller(request: Request):
    """The signed-in seller's id. Every case query is scoped to it."""
    token = request.cookies.get(COOKIE)
    with closing(connect()) as db:
        seller = accounts.session_seller(db, token)
    if seller is None:
        raise HTTPException(401, "Sign in to continue.")
    return seller["id"]


def require_demo():
    if not DEMO:
        raise HTTPException(404, "Demo tools are turned off.")


def parse_upload(payload):
    try:
        return importer.parse_report(payload)
    except importer.ReportError as exc:
        raise HTTPException(422, str(exc)) from exc


def import_rows(db, seller, rows):
    """Adds parsed report rows to the seller's inbox. Returns how many were new."""
    imported = 0
    for ref, status, note, line, raw in rows:
        case_id = db.insert(
            """INSERT INTO cases (seller_id, tracking_ref, courier_status, seller_note, source_row)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT (seller_id, tracking_ref, courier_status, seller_note) DO NOTHING""",
            (seller, ref, status, note, line))
        if case_id is not None:
            imported += 1
            said = f"\u201c{raw}\u201d \u2192 {status}" if raw.lower() != status.lower() else status
            add_event(db, seller, case_id, "imported", f"Imported from courier report (line {line}): {said}")
    return imported


# Synthetic courier reports for demos, each messy in a different way.
SAMPLES = {
    "karachi-weekly-report": ("Karachi weekly report", "Title row, extra columns, CAPS statuses, a delivered parcel, a blank tracking number and a duplicate"),
    "lahore-ndr-export": ("Lahore NDR export", "Semicolon-separated, lowercase headers, Roman Urdu reasons, an RTO row"),
    "islamabad-whatsapp-orders": ("Islamabad WhatsApp orders", "Urdu-script seller notes, mixed-case statuses, a buyer contradicting the refusal"),
    "multan-excel-export": ("Multan Excel export", "Windows (Excel) encoding, vague statuses with the real reason in another column"),
    "rawalpindi-portal-tab": ("Rawalpindi courier portal", "Tab-separated portal download with COD amounts and a parcel still out for delivery"),
}


def sample_path(name):
    if name not in SAMPLES:
        raise HTTPException(404, "No such sample.")
    return ROOT / "samples" / f"{name}.csv"


def import_random_sample(db, seller):
    name = random.choice(list(SAMPLES))
    rows, skipped = importer.parse_report(sample_path(name).read_bytes())
    return {"title": SAMPLES[name][0], "file": f"{name}.csv", "imported": import_rows(db, seller, rows),
            "duplicates": 0, "skipped": skipped, "skipped_count": len(skipped)}


FMT = "%Y-%m-%d %H:%M:%S"


def now(db, seller_id):
    row = db.execute("SELECT value FROM settings WHERE seller_id = ? AND key = 'clock_offset_hours'", (seller_id,)).fetchone()
    offset = float(row["value"]) if row else 0.0
    return (datetime.now(timezone.utc) + timedelta(hours=offset)).strftime(FMT)


def add_event(db, seller_id, case_id, kind, text):
    return db.insert("INSERT INTO events (case_id, kind, text, at) VALUES (?, ?, ?, ?)",
                     (case_id, kind, text, now(db, seller_id)))


def case_context(db, row):
    """Everything the agent and the UI need to know about one case."""
    st = db.execute("SELECT * FROM case_state WHERE case_id = ?", (row["id"],)).fetchone()
    st = dict(st) if st else {"stage": "new", "follow_up_at": None, "attempts": 0, "reminders": 0, "last_action_event": 0}
    events = [dict(e) for e in db.execute("SELECT id, kind, text, at FROM events WHERE case_id = ? ORDER BY id", (row["id"],))]
    current = now(db, row["seller_id"])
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


@app.get("/api/samples")
def list_samples():
    return [{"name": n, "title": t, "about": a, "url": f"/samples/{n}.csv"} for n, (t, a) in SAMPLES.items()]


@app.get("/samples/{name}.csv")
def download_sample(name: str):
    return FileResponse(sample_path(name), filename=f"{name}.csv", media_type="text/csv")


# ---------------------------------------------------------------- accounts

def set_session_cookie(request, response, token):
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(COOKIE, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True,
                        secure=secure, samesite="lax", path="/")


def client_ip(request):
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "unknown")


@app.get("/api/config")
def config():
    """Public: tells the sign-in screen whether to offer sign-up."""
    return {"signup": SIGNUP, "signup_code_required": SIGNUP and bool(SIGNUP_CODE)}


class Signup(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)
    code: str = Field(default="", max_length=200)


@app.post("/api/signup", status_code=201)
def signup(body: Signup, request: Request, response: Response):
    if not SIGNUP:
        raise HTTPException(404, "Sign-up is closed. Ask the admin for an account.")
    if SIGNUP_CODE and not hmac.compare_digest(body.code.strip().encode(), SIGNUP_CODE.encode()):
        raise HTTPException(403, "That invite code is not valid.")
    error, sample = None, None
    with closing(connect()) as db:
        with db:
            try:
                seller_id = accounts.register(db, body.email, body.password, client_ip(request))
                token = accounts.start_session(db, seller_id)
                if DEMO:  # new demo accounts start with a random messy courier report
                    sample = import_random_sample(db, seller_id)
            except accounts.TooManyAttempts:
                error = (429, "Too many new accounts from this network. Try again in an hour.")
            except ValueError as exc:
                error = (409 if "already exists" in str(exc) else 422, str(exc))
    if error:
        raise HTTPException(*error)
    set_session_cookie(request, response, token)
    return {"email": accounts.normalize_email(body.email), "sample": sample}


class Login(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(body: Login, request: Request, response: Response):
    with closing(connect()) as db:
        with db:
            try:
                seller_id = accounts.authenticate(db, body.email, body.password)
            except accounts.TooManyAttempts:
                seller_id = "locked"
            token = accounts.start_session(db, seller_id) if isinstance(seller_id, int) else None
    if seller_id == "locked":
        raise HTTPException(429, "Too many failed sign-ins. Try again in 15 minutes.")
    if token is None:
        raise HTTPException(401, "Wrong email or password.")
    set_session_cookie(request, response, token)
    return {"email": accounts.normalize_email(body.email)}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    with closing(connect()) as db, db:
        accounts.end_session(db, request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, path="/")
    return {"signed_out": True}


@app.get("/api/me")
def me(request: Request):
    with closing(connect()) as db:
        seller = accounts.session_seller(db, request.cookies.get(COOKIE))
    if seller is None:
        raise HTTPException(401, "Sign in to continue.")
    return {"email": seller["email"], "demo_tools": DEMO}


# ---------------------------------------------------------------- cases (always scoped to the seller)

@app.post("/api/imports")
async def import_csv(request: Request, seller: int = Depends(current_seller)):
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_UPLOAD:
            raise HTTPException(413, "Use a CSV of 64 KB or less.")
        payload.extend(chunk)
    rows, skipped = parse_upload(payload)
    with closing(connect()) as db, db:
        imported = import_rows(db, seller, rows)
    return {"imported": imported, "duplicates": len(rows) - imported,
            "skipped": skipped[:importer.MAX_SKIPPED_REPORTED], "skipped_count": len(skipped)}


@app.get("/api/cases")
def list_cases(seller: int = Depends(current_seller)):
    with closing(connect()) as db:
        out = []
        for row in db.execute("SELECT * FROM cases WHERE seller_id = ? ORDER BY id", (seller,)).fetchall():
            ctx = case_context(db, row)
            plan = db.execute("SELECT result, basis_event, planned_at FROM plans WHERE case_id = ?", (row["id"],)).fetchone()
            ctx["plan"] = json.loads(plan["result"]) | {"planned_at": plan["planned_at"]} if plan and plan["basis_event"] == ctx["last_event"] else None
            out.append(ctx)
    rank = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda c: (not c["needs_action"], c["stage"] in ("resolved", "returned"),
                            rank.get((c["plan"] or {}).get("priority"), 1), c["id"]))
    return out


def load_case(db, seller, case_id):
    """Another seller's case is indistinguishable from a missing one."""
    row = db.execute("SELECT * FROM cases WHERE id = ? AND seller_id = ?", (case_id, seller)).fetchone()
    if row is None:
        raise HTTPException(404, "Case not found.")
    return row


@app.post("/api/cases/{case_id}/analyze")
def analyze_case(case_id: int, seller: int = Depends(current_seller)):
    with closing(connect()) as db:
        ctx = case_context(db, load_case(db, seller, case_id))
    plan = agent.analyze(ctx)
    with closing(connect()) as db, db:
        load_case(db, seller, case_id)
        db.execute(
            """INSERT INTO plans (case_id, result, basis_event, planned_at) VALUES (?, ?, ?, ?)
               ON CONFLICT (case_id) DO UPDATE SET result = excluded.result,
               basis_event = excluded.basis_event, planned_at = excluded.planned_at""",
            (case_id, json.dumps(plan, ensure_ascii=False), ctx["last_event"], now(db, seller)))
    return plan


class Approval(BaseModel):
    buyer_message: str = Field(default="", max_length=2000)
    courier_message: str = Field(default="", max_length=2000)


@app.post("/api/cases/{case_id}/approve")
def approve(case_id: int, body: Approval, seller: int = Depends(current_seller)):
    with closing(connect()) as db, db:
        ctx = case_context(db, load_case(db, seller, case_id))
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
        current = now(db, seller)
        follow = (datetime.strptime(current, FMT) + timedelta(hours=hours)).strftime(FMT) if hours else None
        text = f"Approved: {plan['action']} → {agent.STAGES[stage]}"
        if buyer:
            text += f" · To buyer: {buyer}"
        if courier:
            text += f" · To courier: {courier}"
        event_id = add_event(db, seller, case_id, "action", text)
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
def log_update(case_id: int, body: Update, seller: int = Depends(current_seller)):
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Enter the reply text.")
    with closing(connect()) as db, db:
        ctx = case_context(db, load_case(db, seller, case_id))
        if ctx["stage"] in ("resolved", "returned"):
            raise HTTPException(409, "This case is closed.")
        add_event(db, seller, case_id, body.kind, text)
        db.execute("DELETE FROM plans WHERE case_id = ?", (case_id,))
    return {"logged": True}


# ---------------------------------------------------------------- demo helpers (COD_RESOLVE_DEMO=1 only)

class Clock(BaseModel):
    hours: float = Field(gt=0, le=168)


@app.post("/api/clock", dependencies=[Depends(require_demo)])
def advance_clock(body: Clock, seller: int = Depends(current_seller)):
    with closing(connect()) as db, db:
        row = db.execute("SELECT value FROM settings WHERE seller_id = ? AND key = 'clock_offset_hours'", (seller,)).fetchone()
        offset = (float(row["value"]) if row else 0.0) + body.hours
        db.execute("""INSERT INTO settings (seller_id, key, value) VALUES (?, 'clock_offset_hours', ?)
                      ON CONFLICT (seller_id, key) DO UPDATE SET value = excluded.value""", (seller, str(offset)))
        return {"offset_hours": offset, "now": now(db, seller)}


@app.post("/api/reset", dependencies=[Depends(require_demo)])
def reset(seller: int = Depends(current_seller)):
    """Clears only the signed-in seller's cases and demo clock."""
    with closing(connect()) as db, db:
        mine = "SELECT id FROM cases WHERE seller_id = ?"
        for table in ("plans", "actions", "events", "case_state"):
            db.execute(f"DELETE FROM {table} WHERE case_id IN ({mine})", (seller,))
        db.execute("DELETE FROM cases WHERE seller_id = ?", (seller,))
        db.execute("DELETE FROM settings WHERE seller_id = ?", (seller,))
    return {"reset": True}


# ---------------------------------------------------------------- agent

@app.get("/api/agent", dependencies=[Depends(current_seller)])
def agent_status(check: bool = False):
    out = {"enabled": agent.enabled(), "model": agent._working["model"] or agent.MODEL, "policy": agent.POLICY}
    if check and agent.enabled():
        out["available_flash_models"] = agent.discover_models()
    return out


@app.get("/api/agent/selftest", dependencies=[Depends(current_seller)])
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
def export(seller: int = Depends(current_seller)):
    output = io.StringIO()
    writer = csv.writer(output)
    cols = ["tracking_ref", "courier_status", "next_step", "stage_after", "buyer_message", "courier_message", "approved_at"]
    writer.writerow(["tracking_ref", "courier_status", "action", "stage_after", "buyer_message", "courier_message", "approved_at"])
    with closing(connect()) as db:
        rows = db.execute(f"""
            SELECT {", ".join(cols)}
            FROM actions JOIN cases ON cases.id = actions.case_id WHERE cases.seller_id = ? ORDER BY actions.id
        """, (seller,))
        for r in rows:
            row = [r[c] for c in cols]
            row[2] = agent.NEXT_STEPS.get(row[2], (row[2],))[0]
            row[3] = agent.STAGES.get(row[3], row[3])
            writer.writerow(["'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v for v in row])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="approved-actions.csv"'},
    )
