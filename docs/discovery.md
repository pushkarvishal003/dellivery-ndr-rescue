# Dellivery NDR Rescue — Discovery Note

## 1. Users and Current Workflow

- **Customer/consignee:** Receives an NDR message, explains the delivery issue and chooses a supported next step.
- **Delivery operations agent:** Monitors failed deliveries, contacts customers, corrects actionable data and handles exceptions.
- **Ops lead:** Tracks rescue performance, reattempt success, resolution time and operational exceptions.
- **TMS:** Source of truth for shipment, NDR, delivery attempt, address, payment mode, opt-out and RTO state.

The current workflow relies on manual customer contact after a failed delivery attempt. This pilot automates structured first contact through an evaluation chat API. Ambiguous, sensitive or failed cases can be escalated for human review.

## 2. Success Metrics

| Metric | Definition |
|---|---|
| Contact rate | NDR shipments receiving a customer response / eligible NDR shipments contacted |
| Resolution rate | Conversations reaching a verified actionable outcome / conversations started |
| Rescue rate | Eligible NDR shipments with a latest confirmed TMS reattempt, address, or prepaid write and no later confirmed RTO / eligible NDR shipments |
| Reattempt success | Rescued shipments subsequently delivered / shipments reattempted |
| RTO rate | Eligible NDR shipments eventually marked RTO / eligible NDR shipments in the same cohort |
| Time to resolve | Median time from NDR creation to confirmed TMS outcome |
| Human takeover rate | Conversations escalated for human review / conversations started |
| API failure rate | Failed TMS operations / total TMS operations |
| Estimated avoided RTO cost | Qualifying rescued shipments × configured estimate per shipment (default INR 175); excludes opted-out and RTO-confirmed shipments |

**Safety targets:** Zero opt-out violations, duplicate write-backs, unconfirmed address changes and unsupported customer promises.

Dashboard shipment KPIs count distinct normalized, valid AWBs and use the latest
conversation state. Rescue and RTO metrics require the latest confirmed TMS
writeback for the shipment. The avoided-cost figure is an estimate, not actual
profit or confirmed savings.

## 3. Five-Day Pilot Scope

- Start an eligible NDR conversation by AWB through the evaluation endpoint.
- Handle English, Hindi, Hinglish and Tamil conversation flows and explain the failure reason.
- Collect a new delivery slot, corrected address, six-digit pincode, landmark, prepaid preference or refusal.
- Validate pincode and serviceability before address write-back.
- Require customer confirmation before consequential actions.
- Write supported outcomes to TMS: reattempt scheduling, address update, prepaid selection and confirmed RTO.
- Maintain conversation history and a per-shipment event timeline.
- Provide an operations console with live NDRs, conversation history, metrics and human takeover.
- Handle transient TMS failures with bounded retries, exponential backoff, 429 Retry-After and rate limiting below 30 requests/minute.
- Use deterministic idempotency keys for write operations.

## 4. Out of Scope

- Production WhatsApp/SMS messaging, template approval and voice calling.
- Payment collection, refunds, discounts, delivery guarantees or carrier-routing changes.
- Autonomous handling of threats, legal complaints, identity disputes or unclear customer intent.
- Production-scale rollout before authentication, security review and integration validation.

## 5. Risks and Mitigations

- **Lost write response:** Reuse the same idempotency key. Verify TMS replay behaviour and add read-after-write reconciliation before production.
- **API failures and rate limits:** Apply bounded retries, token-bucket rate limiting and human review after exhausted retries.
- **Incorrect address:** Validate pincode and serviceability; require explicit customer confirmation before write-back.
- **Language or intent errors:** Use conservative classification, confirmation and human escalation for uncertain cases.
- **PII exposure:** Encrypt stored addresses and API credentials; mask sensitive data in relevant storage/display flows and shipment timelines. No live LLM integration is active. Any future LLM must receive masked data only.
- **Abuse and opt-out:** Close abusive conversations politely. STOP triggers opt-out and blocks further conversations.
- **Duplicate conversations:** Reuse an existing open conversation, reject opted-out customers and check shipment eligibility.

## 6. Week-One Rollout and Measurement

Begin with sandbox evaluation, followed by a small controlled cohort only after production security and integration checks. Establish a baseline and review daily:

- Eligible NDR volume and customer contact rate.
- Verified rescue rate and subsequent reattempt delivery success.
- Median resolution time and human takeover rate.
- TMS latency, retries, rate-limit responses, failed writes and reconciliation results.
- Opt-out compliance, duplicate writes, address-validation failures and unsupported promises.

**Pilot guardrails:** 100% opt-out compliance, zero duplicate write-backs, zero unconfirmed address changes and zero unsupported refund, discount or delivery promises. Rescue-rate improvement must be measured, not assumed.

## 7. Key Trade-offs and Current Limitations

- Prefer human escalation over an unsafe automated action, even if automation rate falls.
- Prioritize confirmed outcomes and customer safety over conversation volume.
- Use bounded retries rather than indefinite retries.
- The current agent is deterministic and rule-based; live LLM integration is not active.
- Production WhatsApp/SMS is not connected.
- NDR webhooks require `WEBHOOK_SECRET`, timestamp, event ID and HMAC signature
  in production. Replay protection is persistent in SQLite.
- Customer chat defaults to synthetic demonstration mode. Production can require
  a configured signed verification secret without changing the demo URL.
- Reminder scheduling is persistent and bounded. Eligibility excludes customer
  replies, opt-outs, terminal conversations, and human takeover, and only one
  reminder is prepared per conversation. Delivery is provider-configurable: an
  unconfigured provider is `not_configured`, the development mock reports only
  `queued`, and generic acknowledgements are never treated as confirmed
  delivery. Delivery claims are atomic and use a stable idempotency key. HTTP
  429 responses use bounded `Retry-After` retries; 5xx and transport failures
  become `uncertain` and are not resent unless provider-side idempotency is
  confirmed. Stale `sending` records recover to `uncertain` on restart.
- Production authentication and role-based access can be enabled through environment configuration. The challenge/demo dashboard remains directly accessible by default.
- TMS idempotency is used, but read-after-write reconciliation remains a production requirement.
- No performance claims are made for the 2,000 NDR events or 300 real transcripts because the evaluation datasets were not supplied.
