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

## Customer demonstration

- Customer web chat: http://127.0.0.1:8000/chat
- The chat uses the existing conversation orchestration and FakeTMS/temporary
  data for development. It does not require a WhatsApp provider.

For production customer chat access, set `CHAT_VERIFICATION_MODE=signed` and
configure `CHAT_VERIFICATION_SECRET`. Challenge/demo mode remains
`CHAT_VERIFICATION_MODE=demo`.

## Authentication and operator configuration

Operator authentication is optional for local development and should be enabled
for production. Set `OPERATOR_AUTH_ENABLED=true`, configure
`OPERATOR_USERNAME`, `OPERATOR_PASSWORD_HASH`, and `OPERATOR_TOKEN_SECRET`,
then use `POST /api/auth/login` to receive a bearer token. Dashboard and
shipment APIs require that bearer token when authentication is enabled.

Generate password hashes with `app.auth.hash_password(...)` and keep the resulting
hash and signing secret outside source control.

## Database migrations

The application applies versioned, idempotent SQLite migrations automatically
at startup. Before upgrading a production installation, stop traffic and copy
the configured SQLite database file to a timestamped backup location. Do not
delete or reset existing conversations, timeline events, writes, or reminder
records. The migration framework uses transactions and `PRAGMA busy_timeout`;
restart the application after a successful backup and migration.

## Evaluation hooks
Set `EVAL_ENABLED=true` in `.env`.

- `POST /api/eval/conversations` body `{"awb":"...","tms_api_key":"..."}`
- `POST /api/eval/conversations/{id}/messages` body `{"text":"..."}`

The hook response uses the required `{"messages":[{"text":"..."}]}` shape. Do not expose the evaluation routes in a public production deployment unless explicitly required by the evaluator.

## NDR webhook security

Configure `WEBHOOK_SECRET` for `POST /api/webhooks/ndr`. Production senders
must provide timestamp, event-ID and HMAC-SHA256 signature headers. Missing,
invalid or replayed events are rejected.

## Operations Dashboard KPIs
Shipment counts use distinct normalized, valid AWBs; conversation records count
all stored conversations. Status KPIs use the latest conversation for each
shipment, while filters select status only after that latest record is chosen.
Conversations with invalid or missing AWBs remain visible in the conversation
table but are excluded from shipment KPIs.
Rescued and RTO counts require the latest confirmed TMS write for the shipment;
prepared outcomes and pending, failed, or uncertain writes do not count.
`RESCUE_COST_PER_SHIPMENT` defaults to INR 175. Estimated avoided RTO cost is
the qualifying rescued shipment count multiplied by that amount, excluding
opted-out and RTO-confirmed shipments. This is an estimate, not actual profit
or confirmed savings.

## No-reply reminder workflow
`NDR_REMINDER_TIMEOUT_SECONDS` configures the inactivity period (default:
3600 seconds). The persistent scheduler checks at bounded intervals and uses
bounded batches. A customer reply cancels the unsent reminder; opt-out,
conversation closure, resolution, or human takeover also stops pending
automation. Only one reminder can be prepared per conversation. Returning an
already-reminded conversation to AI does not schedule a second reminder.

With no configured provider, the reminder is shown as `not_configured` and is
not sent. The no-reply follow-up window begins when the single reminder is
prepared; a provider-confirmed `sent` or `delivered` result restarts that
window from the provider response time. If there is still no reply at the end
of the window, the conversation moves to `needs_human`. An accepted/queued
result is not treated as delivered. The dashboard keeps the actual provider
state visible; handoff detail distinguishes confirmed delivery from a
not-configured, failed, or uncertain send.

The generic webhook adapter is not a live WhatsApp/SMS integration. It passes
the stable idempotency key in the request body and `Idempotency-Key` header.
HTTP 429 responses honor `Retry-After` (with bounded attempts); 4xx failures
are recorded as failed, while 5xx and transport failures are uncertain and
are not retried unless `REMINDER_PROVIDER_IDEMPOTENT=true` explicitly
confirms provider-side idempotency. Stuck `sending` records recover to
uncertain on restart unless that safe retry is configured. Provider references
are stored separately from idempotency keys.

The `mock` provider is development-only and reports a synthetic `queued`
state; it never claims external delivery. The Operations Dashboard includes
reminder counts, provider configuration status, scheduler timestamps, and
recent reminder history. It does not provide a force-resend control.

Reminder text uses the conversation language (English, Hindi, Hinglish, or
Tamil), a configured brand tone where available, a sanitized NDR reason, and
a short shipment reference. No AI prompt is used for reminder generation.
Schema migration 6 adds reminder context/retry metadata and scheduler state
without deleting existing reminder records.

Configure `REMINDER_PROVIDER=webhook`,
`REMINDER_PROVIDER_WEBHOOK_URL`, and (if required)
`REMINDER_PROVIDER_API_KEY` outside source control. Configure
`REMINDER_PROVIDER_IDEMPOTENT=true` only when the provider contract guarantees
deduplication for repeated requests with the same key. No real provider has
been verified by this local test suite.

## Current pilot limitations
The ZIP datasets were not supplied, so no claims are made about performance on the 2,000 NDR events or 300 real transcripts. The current agent is deterministic and conservative; complete slot parsing, authenticated human takeover, write reconciliation, and integration with a customer messaging provider are the next implementation items before submission. Do not use with live customers until these are completed and tested.
