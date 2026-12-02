# COD Resolve

**A case agent that works each failed cash-on-delivery parcel until it is delivered or returned.**

Pakistani COD sellers lose orders every day to scans like *Customer refused* or *Address incomplete*, often without any proof from the courier. COD Resolve imports the courier's failed-delivery report, investigates each parcel, drafts WhatsApp messages to the buyer (English and Urdu) and the courier, and follows up when the buyer replies or a follow-up falls due. The seller approves every step; nothing is sent automatically.

**Live:** [cod-resolve.vercel.app](https://cod-resolve.vercel.app). Click **Create an account**: your inbox starts with a messy sample courier report, and the agent gets to work. **Demo data** loads a different report each time.

![COD Resolve dashboard](docs/screenshots/dashboard.png)

*A messy courier report imported: 5 failed parcels in, 3 rows skipped with the reason for each, and the agent has planned every case.*

## Features

- **Import real, messy courier reports.** Any export with a tracking number column and a status or reason column: different column names, extra columns, commas, semicolons or tabs, Excel's Windows encoding, a title row, CAPS, English, Roman Urdu or Urdu wording. Usable rows are imported; every skipped row is listed with the reason (delivered, already returning, no tracking number, duplicate…).
- **Tool-using agent.** Gemini reads the case timeline, looks up what the courier status means, reads the seller's policy and checks follow-up timing, then proposes **one** next step with its reasoning, known facts and open questions.
- **Bilingual drafts.** Buyer messages in English and Urdu script, courier messages in English, all editable before approval.
- **Guardrails in code.** Every plan is checked against the case stage, the evidence in the timeline and the seller's policy (re-attempt and reminder limits) before the seller sees it.
- **Safe delivery detection.** A case only closes as delivered when the newest update clearly says so. "Not delivered", "nahi mila", "out for delivery", "received at hub" or a question never close a case.
- **Follow-through.** Logging a buyer reply or courier update, or a follow-up falling due, puts the case back in the agent's inbox.
- **Works without Gemini.** If Gemini is unavailable, a rule-based planner follows the same lifecycle under the same guardrails.
- **Seller accounts.** Sellers create an account (or the admin creates one) and see only their own parcels.
- **Export.** Download every approved action as CSV.

## Screenshots

| | |
|---|---|
| ![Agent plan for a refused parcel](docs/screenshots/case-plan.png) | ![Agent books a re-attempt after the buyer replies](docs/screenshots/buyer-reply.png) |
| **Agent plan.** A "Customer refused" scan has no contact evidence, so the agent asks the buyer and requests the courier's call log. | **Buyer replied** "Haan ji, Friday ko bhej dein". The agent books a re-attempt within the policy limit. |
| ![Drafts, approval and case timeline](docs/screenshots/timeline.png) | ![Create an account](docs/screenshots/sign-up.png) |
| **Approve, log replies, full timeline.** Drafts are editable; every approval and reply is recorded. | **Create an account.** Each seller gets a private inbox. |

## Messy courier reports

Courier wording is mapped onto the three statuses the agent works with:

| Status | Examples it recognises |
|---|---|
| Customer refused | `CNEE REFUSED`, `Refused by consignee`, `Consignee refused to pay COD`, `customer cancelled`, `lene se inkar kar diya`, `انکار` |
| Address incomplete | `Incomplete Address`, `Incorrect address - house not found`, `Out of delivery zone`, `ghar ka pata nahi mila` |
| Customer unavailable | `Consignee not available`, `Phone switched off`, `phone band hai`, `Door locked`, `Call not attended`, `customer na mila`, `asked to deliver next week` |

Column names are matched loosely: `tracking_ref`, `Tracking No.`, `CN #`, `AWB`, `Tracking ID`… for the tracking number; `courier_status`, `Status`, `Delivery Status`… for the status; `Reason`, `Undelivered Reason`, `Remarks`, `Rider Remarks`… for the reason (used when the status is vague, like `Undelivered` or `NDR`); `seller_note`, `Notes`, `Comments`, `Seller Remarks`… for notes.

Rows are skipped, with an explanation, when the parcel was delivered, is already being returned (`RTO`), is still out for delivery, has no failure reason, has no tracking number, or repeats an earlier row. The timeline keeps the courier's original wording, for example *Imported from courier report (line 3): "CNEE REFUSED" → Customer refused*.

### Sample reports

Five synthetic reports in [`samples/`](samples), each messy in a different way. Download them from **Sample reports** in the app.

| File | What's messy |
|---|---|
| `karachi-weekly-report.csv` | Title row, extra columns, CAPS statuses, a delivered parcel, a blank tracking number, a duplicate |
| `lahore-ndr-export.csv` | Semicolon-separated, lowercase headers, Roman Urdu reasons, an RTO row |
| `islamabad-whatsapp-orders.csv` | Urdu-script seller notes, mixed-case statuses, a buyer contradicting the refusal |
| `multan-excel-export.csv` | Windows (Excel) encoding, vague statuses with the real reason in another column |
| `rawalpindi-portal-tab.csv` | Tab-separated portal download with COD amounts and a parcel still out for delivery |

With `COD_RESOLVE_DEMO=1`, every new account starts with one of these at random, and **Demo data** imports a different one each time.

## How it works

```
New ──► Waiting for buyer / Waiting for courier ──► Re-attempt requested ──► Delivered  or  Returned to origin
```

1. **Investigate.** In one turn the agent calls `read_case`, `lookup_courier_status`, `get_seller_policy` and `check_follow_up`.
2. **Decide and draft.** It calls `submit_plan` with one next step (ask the buyer, confirm the address, query the courier, send a reminder, book a re-attempt, close as delivered, return to origin, or wait), the messages, and when to follow up.
3. **Guardrails.** Fixed code rejects plans that are not allowed in the current stage, book a re-attempt without a buyer reply, exceed the re-attempt or reminder limits, close without clear delivery evidence, lack a required message, or contain links.
4. **Seller approves.** Approval moves the case to its next stage and schedules the follow-up.

Default seller policy (in `agent.py`): 2 re-attempts, follow up every 24 hours, 2 reminders per stage, return to origin only if the buyer cancels or the re-attempt limit is reached.

## Tech stack

| Part | Choice |
|---|---|
| Backend | Python 3.10+, FastAPI |
| Agent | Gemini function calling (Flash models, automatic fallback), rule-based planner as backup |
| Frontend | Single `index.html`, no build step |
| Storage | Postgres in production (Supabase), SQLite locally |
| Hosting | Vercel |

```
app.py         API routes, seller scoping
agent.py       case agent, tools, guardrails, rule planner, delivery evidence
importer.py    reads messy courier reports
accounts.py    passwords, sessions, sign-in lockout
db.py          SQLite / Postgres storage
manage.py      create sellers, reset passwords
index.html     the whole UI
samples/       five messy synthetic courier reports
sample.csv     minimal clean example
tests/         pytest suite
```

## Run locally

Locally the app uses a SQLite file, so no database setup is needed. Demo mode adds the **+24h**, **Demo data** and **Reset demo** buttons.

**Mac / Linux**

```sh
git clone https://github.com/MaryumAkram16/Cod.git
cd Cod
python -m pip install -r requirements.txt
python manage.py create-seller you@example.com     # prompts for a password (10+ characters)
COD_RESOLVE_DEMO=1 python -m uvicorn app:app
```

**Windows (Command Prompt)**

```cmd
git clone https://github.com/MaryumAkram16/Cod.git
cd Cod
python -m pip install -r requirements.txt
python manage.py create-seller you@example.com
set "COD_RESOLVE_DEMO=1"
python -m uvicorn app:app
```

Open http://127.0.0.1:8000, sign in, and click **Demo data** (a random sample report each time), or drop one of the files in `samples/` onto the import box. To use Gemini, also set `GEMINI_API_KEY` (`export GEMINI_API_KEY=...` on Mac/Linux, `set "GEMINI_API_KEY=..."` on Windows).

Data is kept in `cases.sqlite3`. A database from the earlier single-user version is refused; delete it, since it only held demo data.

## Deploy (Vercel + Supabase)

Production keeps its data in a **dedicated `cod_resolve` schema with its own login** inside a Supabase project. In the Supabase Table Editor, choose `cod_resolve` in the schema menu to see the app's tables. The login can only reach that schema, so the app can't read or change anything else in the project, and the schema isn't exposed through Supabase's public API.

### 1. Create the schema and login

In Supabase → SQL Editor, run once (use your own long password, letters and numbers only):

```sql
create role cod_resolve login noinherit password 'choose-a-long-password';
create schema cod_resolve authorization cod_resolve;
revoke all on schema cod_resolve from public;
alter role cod_resolve set search_path = cod_resolve;
```

The app creates its tables in that schema on first connection.

### 2. Build `DATABASE_URL`

In Supabase → **Connect** → **Transaction pooler** (port 6543), copy the connection string and change the username from `postgres.<project-ref>` to `cod_resolve.<project-ref>`:

```
postgresql://cod_resolve.<project-ref>:<cod_resolve-password>@<pooler-host>.pooler.supabase.com:6543/postgres
```

Keep this URL secret; never commit it.

### 3. Configure Vercel

Project → Settings → Environment Variables:

| Variable | Value |
|---|---|
| `DATABASE_URL` | the URL from step 2 (Production, and Preview if you use previews) |
| `GEMINI_API_KEY` | your Gemini API key |

Redeploy. Without `DATABASE_URL` the app refuses to store anything (HTTP 503), because Vercel's filesystem is temporary.

### 4. Seller accounts

**Self-service sign-up** (used for the buildathon): set `COD_RESOLVE_SIGNUP=1` in Vercel and redeploy. The sign-in screen then shows **Create an account**. To limit sign-up to people you give a code to, also set `COD_RESOLVE_SIGNUP_CODE` (for example in your submission notes) and the form asks for it. Remove `COD_RESOLVE_SIGNUP` to close sign-up again; existing accounts keep working.

**Admin-created accounts:** run `manage.py` on your computer with the same `DATABASE_URL`:

**Mac / Linux**

```sh
DATABASE_URL='postgresql://cod_resolve....:6543/postgres' python manage.py create-seller seller@example.com
```

**Windows (Command Prompt)**: double quotes around the whole `set`, and each command on its own line

```cmd
set "DATABASE_URL=postgresql://cod_resolve....:6543/postgres"
python manage.py create-seller seller@example.com
```

Other commands: `reset-password EMAIL` (also signs that seller out everywhere) and `list-sellers`. Set `COD_RESOLVE_PASSWORD` to skip the password prompt in scripts.

## Accounts and data isolation

- Every API route except the page itself requires a signed-in seller. Sessions are HttpOnly, SameSite=Lax cookies (Secure over HTTPS), valid for 14 days. Cross-site writes are rejected.
- Every case, plan, action, export and demo clock belongs to the seller who imported it. Another seller's case returns 404.
- Accounts come from self-service sign-up (when `COD_RESOLVE_SIGNUP=1`, optionally with an invite code) or from `manage.py`. Sign-up is limited to 5 new accounts per network per hour.
- Five failed sign-ins for an email lock it for 15 minutes.
- Demo helpers only exist with `COD_RESOLVE_DEMO=1` and only affect the signed-in seller. Leave it unset for real sellers.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | none | Postgres connection string. Required on Vercel. |
| `COD_RESOLVE_DB` | `./cases.sqlite3` | SQLite file when `DATABASE_URL` is not set |
| `GEMINI_API_KEY` | none | Enables the Gemini agent (otherwise the rule planner runs) |
| `GEMINI_MODEL` | `gemini-3.5-flash` | Preferred model; other Flash models are automatic backups |
| `COD_RESOLVE_DEMO` | off | `1` shows the demo clock, demo data and reset, and starts each new sign-up with a random sample report |
| `COD_RESOLVE_SIGNUP` | off | `1` lets visitors create their own account |
| `COD_RESOLVE_SIGNUP_CODE` | none | Invite code required to sign up (only with `COD_RESOLVE_SIGNUP=1`) |
| `COD_RESOLVE_PASSWORD` | none | Password for non-interactive `manage.py` |

## Tests

```sh
python -m pip install -r requirements-dev.txt
python -m pytest
```

To also run the suite on Postgres, point `TEST_DATABASE_URL` at an **empty, disposable** database (the tests wipe it):

```sh
TEST_DATABASE_URL=postgresql://user:pass@localhost/cod_test python -m pytest
```

The suite covers messy report parsing (every sample file, column and wording variants, encodings, separators, skipped rows), delivery detection (positive, negated and ambiguous updates in English, Roman Urdu and Urdu), the planner and guardrails, sign-up, sign-in and lockout, isolation between sellers, demo tools and storage rules.

## Limits

- Messages are drafts: the seller copies them to WhatsApp and the courier portal. Nothing is sent automatically.
- Courier statuses supported: *Customer refused*, *Address incomplete*, *Customer unavailable*.
- `samples/` and `sample.csv` are synthetic data.
