# Dellivery NDR Rescue

A 5-day pilot implementation for failed COD delivery recovery. FastAPI backend, TMS client, evaluation hooks, SQLite timeline, and lightweight ops console.

## Run locally (Windows PowerShell)

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Create a sandbox tenant key using the TMS API:

```powershell
$body = @{ name = "NDR Rescue Pilot" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants" -ContentType "application/json" -Body $body
```

Put the returned key in `.env` as `TMS_API_KEY`. Then run:

```powershell
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. API docs: http://127.0.0.1:8000/docs

## Evaluation hooks
Set `EVAL_ENABLED=true` in `.env`.

- `POST /api/eval/conversations` body `{"awb":"...","tms_api_key":"..."}`
- `POST /api/eval/conversations/{id}/messages` body `{"text":"..."}`

The hook response uses the required `{"messages":[{"text":"..."}]}` shape. Do not expose the evaluation routes in a public production deployment unless explicitly required by the evaluator.

## Current pilot limitations
The ZIP datasets were not supplied, so no claims are made about performance on the 2,000 NDR events or 300 real transcripts. The current agent is deterministic and conservative; complete slot parsing, multi-turn address/pincode validation, reminder scheduling, authenticated human takeover, and write reconciliation are the next implementation items before submission. Do not use with live customers until these are completed and tested.
