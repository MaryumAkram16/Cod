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

`agent.py` runs a Gemini case agent on each failed delivery. It reads the courier status and seller note, separates known facts from what is uncertain, flags contradictions, picks a next step from a fixed list, sets a priority, and drafts English/Urdu buyer messages and a courier query. Deterministic guardrails check every answer; if Gemini is unavailable or returns something unusable, the rule templates take over. Nothing is sent: the seller approves.

Set `GEMINI_API_KEY` (and optionally `GEMINI_MODEL`, default `gemini-3.5-flash`, with other available Flash models as automatic backups) to enable Gemini. On Vercel, add it under Project Settings → Environment Variables and redeploy.
