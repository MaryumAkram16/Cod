# COD Resolve

Local Buildathon prototype for reviewing failed cash-on-delivery parcels. Import a sample courier CSV, compare the courier status with the seller note, edit the proposed buyer message, approve it, and export approved follow-ups.

## Run locally

```sh
python -m pip install -r requirements.txt
python -m uvicorn app:app
```

Open http://127.0.0.1:8000 and import `sample.csv`. The local SQLite database is created automatically. Set `COD_RESOLVE_DB` to override its path.

The first milestone uses deterministic suggestions and synthetic data. It is a single-user local prototype. Gemini evidence interpretation, hosted storage, and deployment are follow-on work. Approving a draft records the seller's decision locally.
