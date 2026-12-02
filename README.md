# COD Resolve

Buildathon prototype for reviewing failed cash-on-delivery parcels. Import a sample courier CSV, compare the courier status with the seller note, edit the proposed buyer message, approve it, and export approved follow-ups.

## Run locally

```sh
python -m pip install -r requirements.txt
python manage.py create-seller you@example.com     # prompts for a password (10+ characters)
COD_RESOLVE_DEMO=1 python -m uvicorn app:app
```

Open http://127.0.0.1:8000, sign in, and click **Demo data** (or import `sample.csv`). Locally, data is kept in `cases.sqlite3`; set `COD_RESOLVE_DB` to use another file. A database from the earlier single-user version is refused; delete it, since it only held demo data.

## Accounts and data isolation

- Every API route except the page itself requires a signed-in seller. Sessions are HttpOnly, SameSite=Lax cookies (Secure over HTTPS), valid 14 days. Cross-site writes are rejected.
- Every case, plan, action, export and demo clock is scoped to the seller who imported it. Another seller's case returns 404.
- There is no public sign-up. Create pilot accounts with `python manage.py create-seller EMAIL`, change a password with `reset-password` (signs that seller out everywhere), and list accounts with `list-sellers`. Set `COD_RESOLVE_PASSWORD` for non-interactive use.
- Five failed sign-ins for an email lock it for 15 minutes.
- Demo helpers (`+24h` clock, **Reset demo**, **Demo data**) only exist when `COD_RESOLVE_DEMO=1`, and only affect the signed-in seller. Leave it unset for a pilot.

## Storage

| Where | Storage |
|---|---|
| Local | SQLite file (`COD_RESOLVE_DB`, default `./cases.sqlite3`) |
| Hosted | Postgres via `DATABASE_URL` |
| Vercel without `DATABASE_URL` | Refused (HTTP 503): Vercel's filesystem is temporary and would lose seller data |

Tables are created on first connection. For Supabase, use the pooler connection string (Project → Connect → Transaction pooler, port 6543). Run `manage.py` with the same `DATABASE_URL` to create sellers in the hosted database.

## Tests

```sh
python -m pip install -r requirements-dev.txt
python -m pytest
TEST_DATABASE_URL=postgresql://user:pass@localhost/cod_test python -m pytest   # also runs on Postgres (wipes that database)
```

## Case agent

`agent.py` is a tool-using agent that works each failed parcel through a lifecycle: New → Waiting for buyer/courier → Re-attempt requested → Delivered or Returned.

On every run Gemini decides which tools to call (`read_case`, `lookup_courier_status`, `get_seller_policy`, `check_follow_up`), then calls `submit_plan` with one next step, buyer (English/Urdu) and courier messages, and a follow-up time. Fixed-code guardrails check the plan against the current stage, the evidence in the timeline (e.g. no re-attempt without a buyer reply) and the seller policy (re-attempt and reminder limits). The seller approves each plan; approval moves the case and schedules the follow-up. Logging a buyer reply or courier update, or a follow-up falling due, puts the case back in the agent's inbox. If Gemini is unavailable, a rule-based planner follows the same lifecycle.

Demo helpers (with `COD_RESOLVE_DEMO=1`): `+24h` moves your demo clock so follow-ups fall due; `Reset demo` clears your own cases.

A case closes as delivered only when the newest courier update or buyer reply clearly says so: negated ("not delivered", "nahi mila"), failed, pending ("out for delivery", "received at hub") or ambiguous updates never close a case, in either planner.

Set `GEMINI_API_KEY` (and optionally `GEMINI_MODEL`, default `gemini-3.5-flash`, with other available Flash models as automatic backups). On Vercel, add it and `DATABASE_URL` under Project Settings → Environment Variables and redeploy.
