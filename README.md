# COD Resolve

Local Buildathon prototype for reviewing failed cash-on-delivery parcels. Import a sample courier CSV, compare the courier status with the seller note, edit the proposed buyer message, approve it, and export approved follow-ups.

## Run locally

```sh
python -m pip install -r requirements.txt
python -m uvicorn app:app
```

Open http://127.0.0.1:8000 and import `sample.csv`. The local SQLite database is created automatically. Set `COD_RESOLVE_DB` to override its path.

The first milestone uses deterministic suggestions and synthetic data. It is a single-user local prototype. Gemini evidence interpretation, hosted storage, and deployment are follow-on work. Approving a draft records the seller's decision locally.

## Case agent

`agent.py` is a tool-using agent that works each failed parcel through a lifecycle: New → Waiting for buyer/courier → Re-attempt requested → Delivered or Returned.

On every run Gemini decides which tools to call (`read_case`, `lookup_courier_status`, `get_seller_policy`, `check_follow_up`), then calls `submit_plan` with one next step, buyer (English/Urdu) and courier messages, and a follow-up time. Fixed-code guardrails check the plan against the current stage, the evidence in the timeline (e.g. no re-attempt without a buyer reply) and the seller policy (re-attempt and reminder limits). The seller approves each plan; approval moves the case and schedules the follow-up. Logging a buyer reply or courier update, or a follow-up falling due, puts the case back in the agent's inbox. If Gemini is unavailable, a rule-based planner follows the same lifecycle.

Demo helpers: `+24h` moves the demo clock so follow-ups fall due; `Reset demo` clears everything.

Set `GEMINI_API_KEY` (and optionally `GEMINI_MODEL`, default `gemini-3.5-flash`, with other available Flash models as automatic backups). On Vercel, add it under Project Settings → Environment Variables and redeploy.
