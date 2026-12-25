import asyncio
import json
import re
import sqlite3
from datetime import datetime, timezone
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse

from .config import TMS_API_KEY
from .tms import TMSClient
from .store import db
from .security import mask_pii
from .auth import require_operator
from .config import (
    LIVE_NDR_MAX_PAGES,
    REMINDER_MAX_ATTEMPTS,
    REMINDER_PROVIDER_IDEMPOTENT,
    REMINDER_TIMEOUT_SECONDS,
    RESCUE_COST_PER_SHIPMENT,
)
from .reminders import (
    cancel_automated_reminder,
    queue_safe_reminder_retry,
    reminder_provider_name,
)


router = APIRouter()
METRICS_AWB_PATTERN = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,127}")
SAFE_CONVERSATION_OUTCOMES = {
    "address_collect",
    "address_confirm",
    "reattempt",
    "prepaid",
    "rto_confirm",
    "opt_out",
    "opted_out",
    "abusive_message",
    "not_ordered",
    "rto_confirmed",
    "reattempt_scheduled",
    "prepaid_updated",
    "address_updated",
    "closed_politely",
    "rto_confirmation_uncertain",
    "unrecognized_delivery_request",
}


def safe_conversation_outcome(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        parsed = value
    if isinstance(parsed, dict):
        parsed = parsed.get("action") or parsed.get("outcome")
    if not isinstance(parsed, str):
        return "other"
    normalized = parsed.strip().lower()
    return (
        normalized
        if normalized in SAFE_CONVERSATION_OUTCOMES
        else "other"
    )


def _normalized_metrics_awb(value):
    if not isinstance(value, str):
        return None
    awb = value.strip().upper()
    return awb if METRICS_AWB_PATTERN.fullmatch(awb) else None


# --------------------------------------------------
# LIVE NDR FROM TMS
# --------------------------------------------------


LIVE_NDR_CACHE_TTL_SECONDS = 300
_live_ndr_cache = None
_live_ndr_cache_time = 0.0
_live_ndr_cache_client_class = None
_live_ndr_lock = asyncio.Lock()


@router.get("/api/ops/live-ndr")
async def live_ndr(operator=Depends(require_operator)):
    global _live_ndr_cache, _live_ndr_cache_time
    global _live_ndr_cache_client_class

    if not TMS_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="TMS API key is not configured"
        )

    async with _live_ndr_lock:
        now = time.monotonic()

        if (
            _live_ndr_cache is not None
            and _live_ndr_cache_client_class is TMSClient
            and now - _live_ndr_cache_time < LIVE_NDR_CACHE_TTL_SECONDS
        ):
            return {**_live_ndr_cache, "cached": True}

        t = TMSClient(TMS_API_KEY)

        try:
            result = await t.get_ndr(
                status="open",
                per_page=50,
                max_pages=LIVE_NDR_MAX_PAGES,
                return_status=True,
                timeout_seconds=150,
            )

            rows = result["rows"]

            for item in rows:
                customer = item.get("customer") or {}
                item["language"] = (
                    item.get("language")
                    or customer.get("preferred_language")
                    or "-"
                )

            response_data = {
                "total": len(rows),
                "fetched": len(rows),
                "complete": result["complete"],
                "warning": result["warning"],
                "fetched_pages": result["fetched_pages"],
                "ndr": rows,
                "cached": False,
            }

            # Only complete results replace the cache.
            if result["complete"]:
                _live_ndr_cache = response_data
                _live_ndr_cache_time = time.monotonic()
                _live_ndr_cache_client_class = TMSClient

            return response_data

        except HTTPException:
            raise
        except Exception:
            print("Live NDR error; sensitive details suppressed")
            raise HTTPException(
                status_code=502,
                detail="Unable to fetch live NDR from TMS"
            )
        finally:
            await t.close()


# --------------------------------------------------
# DASHBOARD PAGE
# --------------------------------------------------

@router.get("/ops", response_class=HTMLResponse)
async def ops_dashboard():
    return DASHBOARD_HTML


# --------------------------------------------------
# CONVERSATIONS API
# --------------------------------------------------

@router.get("/api/ops/conversations")
async def ops_conversations(
    status: str = Query(default="all"),
    q: str = Query(default=""),
    latest_only: bool = Query(default=True),
    operator=Depends(require_operator),
):
    c = db()

    try:
        params = []
        status_filter = status.strip().lower()
        search_filter = q.strip()
        if latest_only:
            sql = """
                WITH ranked AS (
                    SELECT
                        cv.id,
                        cv.awb,
                        cv.status,
                        cv.language,
                        cv.outcome,
                        cv.created_at,
                        (
                            SELECT COUNT(*)
                            FROM messages m
                            WHERE m.conversation_id=cv.id
                        ) AS message_count,
                        ROW_NUMBER() OVER (
                            PARTITION BY CASE
                                WHEN TRIM(COALESCE(cv.awb, '')) = ''
                                    THEN 'conversation:' || cv.id
                                ELSE UPPER(TRIM(cv.awb))
                            END
                            ORDER BY cv.created_at DESC, cv.id DESC
                        ) AS awb_rank
                    FROM conversations cv
                )
                SELECT id, awb, status, language, outcome, created_at,
                       message_count
                FROM ranked
                WHERE awb_rank=1
            """
        else:
            sql = """
                SELECT
                    cv.id,
                    cv.awb,
                    cv.status,
                    cv.language,
                    cv.outcome,
                    cv.created_at,
                    (
                        SELECT COUNT(*)
                        FROM messages m
                        WHERE m.conversation_id=cv.id
                    ) AS message_count
                FROM conversations cv
                WHERE 1=1
            """

        if status_filter != "all":
            sql += " AND LOWER(TRIM(COALESCE(status, ''))) = ?"
            params.append(status_filter)
        if search_filter:
            sql += " AND UPPER(COALESCE(awb, '')) LIKE UPPER(?)"
            params.append("%" + search_filter + "%")

        sql += " ORDER BY created_at DESC, id DESC LIMIT 500"

        rows = c.execute(sql, params).fetchall()

        conversations = []
        for row in rows:
            item = dict(row)
            item["outcome"] = safe_conversation_outcome(item["outcome"])
            conversations.append(item)
        return {"conversations": conversations}

    finally:
        c.close()


# --------------------------------------------------
# CONVERSATION HISTORY API
# --------------------------------------------------

@router.get("/api/ops/conversations/{conversation_id}/history")
async def ops_conversation_history(
    conversation_id: str,
    operator=Depends(require_operator),
):
    c = db()

    try:
        conversation = c.execute(
            "SELECT * FROM conversations WHERE id=?",
            (conversation_id,)
        ).fetchone()

        if not conversation:
            raise HTTPException(404, "Conversation not found")

        messages = c.execute(
            """
            SELECT role, text, created_at
            FROM messages
            WHERE conversation_id=?
            ORDER BY created_at, id
            """,
            (conversation_id,)
        ).fetchall()

        conversation_data = {
            key: conversation[key]
            for key in ("id", "awb", "status", "language", "outcome", "created_at")
        }
        conversation_data["outcome"] = safe_conversation_outcome(
            conversation_data["outcome"]
        )
        safe_messages = []
        for message in messages:
            safe_messages.append({
                **safe_conversation_message(
                    message["role"],
                    message["text"],
                ),
                "created_at": message["created_at"],
            })

        return {
            "conversation": conversation_data,
            "messages": safe_messages,
        }
    finally:
        c.close()


@router.get("/api/ops/shipments/{awb}/conversations")
async def ops_shipment_conversations(
    awb: str,
    operator=Depends(require_operator),
):
    c = db()
    try:
        rows = c.execute(
            """
            SELECT id, awb, status, language, outcome, created_at,
                   (SELECT COUNT(*) FROM messages m
                    WHERE m.conversation_id=conversations.id) AS message_count
            FROM conversations
            WHERE UPPER(TRIM(COALESCE(awb, '')))=UPPER(TRIM(?))
            ORDER BY created_at DESC, id DESC
            """,
            (awb,),
        ).fetchall()
        conversations = []
        for row in rows:
            item = dict(row)
            item["outcome"] = safe_conversation_outcome(item["outcome"])
            conversations.append(item)
        return {"awb": awb, "conversations": conversations}
    finally:
        c.close()


# --------------------------------------------------
# TMS SHIPMENT TIMELINE API
# --------------------------------------------------

TIMELINE_TMS_TIMEOUT_SECONDS = 15
TIMELINE_AWB_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
TIMELINE_ADDRESS_MARKERS = re.compile(
    r"\b(?:address|flat|house|building|street|st\.?|road|rd\.?|lane|ln\.?|"
    r"colony|apartment|apt\.?|landmark|pin\s*code|pincode|sector|cross|layout|"
    r"पता|मकान|घर|गली|सड़क|मार्ग|पिन\s*कोड|मोहल्ला|इलाका|फ्लैट|"
    r"முகவரி|வீடு|தெரு|சாலை|அஞ்சல்\s*குறியீடு|குடியிருப்பு|அடுக்குமாடி)\b",
    re.IGNORECASE,
)


def _safe_timeline_detail(event_name, detail):
    detail = detail if isinstance(detail, str) else ""
    if (
        "ADDRESS" in event_name.upper()
        or TIMELINE_ADDRESS_MARKERS.search(detail)
        or re.search(r"(?<!\d)\d{6}(?!\d)", detail)
    ):
        return "Address details hidden for privacy."
    if event_name.upper() == "HUMAN_REVIEW_REQUIRED":
        return "Conversation escalated for human review."
    return mask_pii(detail)


def safe_conversation_message(role, text):
    actor_by_role = {
        "customer": "Customer",
        "assistant": "AI",
        "human": "Human Operator",
        "system": "System",
    }
    normalized_role = str(role or "").lower()
    safe_role = normalized_role if normalized_role in actor_by_role else "system"
    return {
        "role": safe_role,
        "actor": actor_by_role.get(normalized_role, "System"),
        "text": _safe_timeline_detail(
            "CONVERSATION_" + safe_role.upper(),
            text or "",
        ),
    }


def _timeline_event(
    at,
    event_name,
    detail,
    source,
    *,
    action=None,
    status=None,
    dedupe_key=None,
):
    result = {
        "at": at,
        "event": event_name,
        "detail": _safe_timeline_detail(event_name, detail),
        "source": source,
    }
    if action:
        result["action"] = mask_pii(str(action))
    if status:
        result["status"] = mask_pii(str(status))
    if dedupe_key is not None:
        result["_dedupe_key"] = dedupe_key
    return result


def _timeline_sort_key(item):
    at = item.get("at")
    if at is None:
        return (1, 0.0)
    try:
        if isinstance(at, (int, float)):
            timestamp = float(at)
        else:
            parsed = datetime.fromisoformat(
                str(at).replace("Z", "+00:00")
            )
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            timestamp = parsed.timestamp()
        return (0, timestamp)
    except (OverflowError, TypeError, ValueError):
        return (1, 0.0)


def _finalize_timeline(events):
    unique = []
    seen = set()
    for item in events:
        key = item.pop(
            "_dedupe_key",
            (
                item.get("source"),
                item.get("at"),
                item.get("event"),
                item.get("detail"),
                item.get("action"),
                item.get("status"),
            ),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return sorted(unique, key=_timeline_sort_key)


def _load_local_shipment_timeline(awb):
    c = db()
    try:
        local_events = []
        rows = c.execute(
            """
            SELECT id, event, detail, created_at
            FROM timeline
            WHERE awb=?
            """,
            (awb,),
        ).fetchall()
        for row in rows:
            event_name = str(row["event"] or "UNKNOWN")
            local_events.append(
                _timeline_event(
                    row["created_at"],
                    event_name,
                    row["detail"],
                    "LOCAL",
                    dedupe_key=(
                        "timeline",
                        row["created_at"],
                        event_name,
                        row["detail"],
                    ),
                )
            )

        messages = c.execute(
            """
            SELECT m.id, m.role, m.created_at
            FROM messages m
            JOIN conversations cv ON cv.id=m.conversation_id
            WHERE cv.awb=?
            """,
            (awb,),
        ).fetchall()
        for message in messages:
            role = str(message["role"] or "").lower()
            if role == "customer":
                event_name = "CUSTOMER_MESSAGE"
                detail = "Customer message received; content hidden for privacy."
            elif role in ("assistant", "agent"):
                event_name = "AGENT_MESSAGE"
                detail = "Agent response recorded."
            else:
                event_name = "CONVERSATION_MESSAGE"
                detail = "Conversation message recorded; content hidden for privacy."
            local_events.append(
                _timeline_event(
                    message["created_at"],
                    event_name,
                    detail,
                    "LOCAL",
                    dedupe_key=("message", message["id"]),
                )
            )

        writes = c.execute(
            """
            SELECT idempotency_key, action, status, created_at, updated_at
            FROM write_reconciliation
            WHERE awb=?
            """,
            (awb,),
        ).fetchall()
        for write in writes:
            action = str(write["action"] or "shipment action")
            status = str(write["status"] or "unknown")
            local_events.append(
                _timeline_event(
                    write["updated_at"] or write["created_at"],
                    "WRITE_RECONCILIATION",
                    f"Local write reconciliation: {action} ({status}).",
                    "LOCAL",
                    action=action,
                    status=status,
                    dedupe_key=("write", write["idempotency_key"]),
                )
            )

        return _finalize_timeline(local_events)
    finally:
        c.close()


def _normalize_tms_timeline(events):
    normalized = []
    for item in events:
        if not isinstance(item, dict):
            continue
        raw_event = item.get("event")
        event_name = (
            str(raw_event).strip()
            if isinstance(raw_event, str) and raw_event.strip()
            else "UNKNOWN"
        )
        detail = item.get("detail")
        detail = detail if isinstance(detail, str) else ""
        at = item.get("at")
        if not isinstance(at, (str, int, float)):
            at = None
        normalized.append(
            _timeline_event(
                at,
                event_name,
                detail,
                "TMS",
                action=item.get("action"),
                status=item.get("status"),
            )
        )
    return _finalize_timeline(normalized)


@router.get("/api/ops/conversations/{conversation_id}/timeline")
async def ops_shipment_timeline(
    conversation_id: str,
    operator=Depends(require_operator),
):
    c = db()
    try:
        row = c.execute(
            "SELECT awb FROM conversations WHERE id=?",
            (conversation_id,)
        ).fetchone()
    except sqlite3.Error as exc:
        raise HTTPException(
            503,
            "Unable to load shipment timeline",
        ) from exc
    finally:
        c.close()

    if not row:
        raise HTTPException(404, "Conversation not found")

    awb = row["awb"].strip() if isinstance(row["awb"], str) else ""
    if not TIMELINE_AWB_PATTERN.fullmatch(awb):
        raise HTTPException(422, "Conversation has no valid AWB")

    tms_warning = None
    tms_empty = False
    if not TMS_API_KEY:
        tms_warning = "TMS API key is not configured"
    else:
        t = TMSClient(TMS_API_KEY)
        try:
            shipment = await asyncio.wait_for(
                t.shipment(awb),
                timeout=TIMELINE_TMS_TIMEOUT_SECONDS,
            )
            if not isinstance(shipment, dict):
                raise ValueError("TMS shipment response is invalid")

            raw_events = shipment.get("timeline")
            if raw_events is None:
                tms_warning = "TMS response did not include a timeline"
            elif not isinstance(raw_events, list):
                tms_warning = "TMS response contained an invalid timeline"
            else:
                tms_events = _normalize_tms_timeline(raw_events)
                if tms_events:
                    return {
                        "awb": awb,
                        "timeline": tms_events,
                        "source": "tms",
                        "warning": None,
                    }
                tms_empty = True
                tms_warning = "TMS timeline contains no events"
        except TimeoutError:
            tms_warning = "TMS timeline request timed out"
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code in (401, 403):
                tms_warning = f"TMS timeline authentication failed (HTTP {status_code})"
            elif status_code == 429:
                tms_warning = "TMS timeline rate limited (HTTP 429)"
            elif status_code >= 500:
                tms_warning = f"TMS timeline service error (HTTP {status_code})"
            else:
                tms_warning = f"TMS timeline request failed (HTTP {status_code})"
        except httpx.RequestError:
            tms_warning = "TMS timeline network request failed"
        except (TypeError, ValueError):
            tms_warning = "TMS returned an invalid shipment timeline"
        finally:
            await t.close()

    try:
        local_events = _load_local_shipment_timeline(awb)
    except sqlite3.Error:
        return {
            "awb": awb,
            "timeline": [],
            "source": "unavailable",
            "warning": "TMS timeline unavailable and local history could not be loaded",
        }

    if local_events:
        return {
            "awb": awb,
            "timeline": local_events,
            "source": "local",
            "warning": tms_warning,
        }
    if tms_empty:
        return {
            "awb": awb,
            "timeline": [],
            "source": "tms",
            "warning": None,
        }
    if tms_warning:
        return {
            "awb": awb,
            "timeline": [],
            "source": "unavailable",
            "warning": tms_warning + "; no local events are available",
        }
    return {
        "awb": awb,
        "timeline": [],
        "source": "local",
        "warning": None,
    }


@router.get("/api/ops/conversations/{conversation_id}/activity")
async def ops_conversation_activity(
    conversation_id: str,
    operator=Depends(require_operator),
):
    c = db()
    try:
        conversation = c.execute(
            "SELECT awb FROM conversations WHERE id=?",
            (conversation_id,)
        ).fetchone()

        if not conversation:
            raise HTTPException(404, "Conversation not found")

        rows = c.execute(
            """
            SELECT id, event, detail, created_at
            FROM timeline
            WHERE awb=?
            ORDER BY id
            """,
            (conversation["awb"],)
        ).fetchall()

        activity = []
        actor_by_event = {
            "HUMAN_TAKEOVER": "Human Operator",
            "RETURN_TO_AI": "Human Operator",
            "OPT_OUT": "Customer",
            "CONVERSATION_CLOSED": "Customer",
            "HUMAN_REVIEW_REQUIRED": "AI",
            "REATTEMPT_SCHEDULED": "AI",
            "ADDRESS_UPDATED": "AI",
            "PAYMENT_MODE_UPDATED": "AI",
            "RTO_CONFIRMED": "AI",
        }
        status_by_event = {
            "CONVERSATION_STARTED": "open",
            "HUMAN_TAKEOVER": "needs_human",
            "HUMAN_REVIEW_REQUIRED": "needs_human",
            "RETURN_TO_AI": "open",
            "OPT_OUT": "opted_out",
            "CONVERSATION_CLOSED": "closed",
            "REATTEMPT_SCHEDULED": "resolved",
            "ADDRESS_UPDATED": "resolved",
            "PAYMENT_MODE_UPDATED": "resolved",
            "RTO_CONFIRMED": "closed",
        }
        for row in rows:
            event_name = row["event"]
            detail = row["detail"] or ""
            if event_name == "HUMAN_TAKEOVER":
                detail = "Conversation assigned for human review."
            elif event_name == "RETURN_TO_AI":
                detail = "Conversation explicitly returned to AI."
            item = _timeline_event(
                row["created_at"],
                event_name,
                detail,
                "LOCAL",
            )
            item["actor"] = actor_by_event.get(event_name, "System")
            if event_name in status_by_event:
                item["status"] = status_by_event[event_name]
            if event_name in {
                "REATTEMPT_SCHEDULED",
                "ADDRESS_UPDATED",
                "PAYMENT_MODE_UPDATED",
                "RTO_CONFIRMED",
            }:
                item["confirmation"] = "TMS_CONFIRMED"
            activity.append(item)

        message_rows = c.execute(
            """
            SELECT id, role, text, created_at
            FROM messages
            WHERE conversation_id=?
            ORDER BY created_at, id
            """,
            (conversation_id,),
        ).fetchall()
        event_by_role = {
            "customer": "CUSTOMER_MESSAGE",
            "assistant": "AI_RESPONSE",
            "human": "HUMAN_OPERATOR_MESSAGE",
            "system": "SYSTEM_MESSAGE",
        }
        for row in message_rows:
            role = str(row["role"] or "").lower()
            safe_message = safe_conversation_message(
                role,
                row["text"],
            )
            event_name = event_by_role.get(role, "CONVERSATION_MESSAGE")
            item = _timeline_event(
                row["created_at"],
                event_name,
                safe_message["text"],
                "LOCAL",
            )
            item["actor"] = safe_message["actor"]
            activity.append(item)

        activity.sort(key=_timeline_sort_key)

        return {"activity": activity}
    finally:
        c.close()


# --------------------------------------------------
# METRICS API
# --------------------------------------------------

@router.get("/api/ops/metrics")
async def ops_metrics(operator=Depends(require_operator)):
    c = db()

    try:
        conversation_rows = c.execute(
            """
            SELECT id, awb, status, outcome
            FROM conversations
            ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
        latest_by_awb = {}
        for row in conversation_rows:
            awb = _normalized_metrics_awb(row["awb"])
            if awb is not None and awb not in latest_by_awb:
                latest_by_awb[awb] = row

        shipment_awbs = set(latest_by_awb)
        latest_statuses = {
            awb: str(row["status"] or "").strip().lower()
            for awb, row in latest_by_awb.items()
        }
        latest_outcomes = {
            awb: str(row["outcome"] or "").strip().lower()
            for awb, row in latest_by_awb.items()
        }
        write_rows = c.execute(
            """
            SELECT rowid, awb, action
            FROM write_reconciliation
            WHERE LOWER(TRIM(status))='confirmed'
              AND LOWER(TRIM(action)) IN (
                  'reattempt', 'address', 'payment-mode', 'rto'
              )
            ORDER BY updated_at DESC, rowid DESC
            """
        ).fetchall()
        latest_confirmed_write = {}
        for row in write_rows:
            awb = _normalized_metrics_awb(row["awb"])
            if awb in shipment_awbs and awb not in latest_confirmed_write:
                latest_confirmed_write[awb] = str(row["action"]).strip().lower()

        rescued_awbs = {
            awb
            for awb, action in latest_confirmed_write.items()
            if action in {"reattempt", "address", "payment-mode"}
            and latest_outcomes[awb] != "not_ordered"
        }
        opted_out_awbs = {
            awb
            for awb in shipment_awbs
            if latest_statuses[awb] == "opted_out"
            or latest_outcomes[awb] == "opt_out"
        }
        qualifying_rescued_awbs = rescued_awbs - opted_out_awbs
        rto_awbs = {
            awb
            for awb, action in latest_confirmed_write.items()
            if action == "rto"
        }
        status_counts = {
            status: sum(value == status for value in latest_statuses.values())
            for status in ("open", "needs_human", "resolved")
        }
        cost_per_shipment = RESCUE_COST_PER_SHIPMENT

        return {
            "total": len(shipment_awbs),
            "total_shipments": len(shipment_awbs),
            "total_conversations": len(conversation_rows),
            "conversation_count": len(conversation_rows),
            "open": status_counts["open"],
            "needs_human": status_counts["needs_human"],
            "resolved": status_counts["resolved"],
            "opted_out": len(opted_out_awbs),
            "rescued": len(rescued_awbs),
            "qualifying_rescued_shipments": len(qualifying_rescued_awbs),
            "rto_confirmed": len(rto_awbs),
            "rescue_cost_per_shipment": cost_per_shipment,
            "rescue_cost_currency": "INR",
            "estimated_rescue_cost": (
                len(qualifying_rescued_awbs) * cost_per_shipment
            ),
            "semantics": {
                "shipment_metrics": (
                    "latest conversation per normalized, valid AWB"
                ),
                "invalid_awb_conversations": (
                    "visible in conversation lists but excluded from "
                    "shipment metrics"
                ),
                "conversation_count": "conversation records",
                "status_metrics": (
                    "current status of the latest conversation per valid AWB"
                ),
                "opted_out": "latest conversation state per unique AWB",
                "rescued": (
                    "latest confirmed TMS write per AWB, excluding "
                    "not_ordered and later confirmed RTO"
                ),
                "estimated_rescue_cost": (
                    "qualifying rescued shipments excluding opted-out "
                    "shipments; estimated avoided RTO cost, not profit"
                ),
            },
        }

    finally:
        c.close()


@router.get("/api/ops/write-reconciliation")
async def ops_write_reconciliation(operator=Depends(require_operator)):
    c = db()
    try:
        c.execute(
            """
            INSERT OR IGNORE INTO write_reconciliation
            (idempotency_key, awb, action, status, error_category,
             created_at, updated_at)
            SELECT
                idempotency_key,
                COALESCE(awb, ''),
                COALESCE(action, 'unknown'),
                CASE WHEN result IS NULL THEN 'uncertain' ELSE 'confirmed' END,
                CASE WHEN result IS NULL THEN 'legacy_write_result_missing' ELSE NULL END,
                datetime('now'),
                datetime('now')
            FROM writes
            """
        )
        c.commit()
        rows = c.execute(
            """
            SELECT idempotency_key, awb, action, status,
                   error_category, created_at, updated_at
            FROM write_reconciliation
            ORDER BY created_at DESC
            LIMIT 500
            """
        ).fetchall()
        return {
            "writes": [
                {
                    "idempotency_key": row["idempotency_key"],
                    "awb": row["awb"],
                    "action": row["action"],
                    "status": row["status"],
                    "error_category": row["error_category"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ]
        }
    finally:
        c.close()


@router.get("/api/ops/reminders")
async def ops_reminders(operator=Depends(require_operator)):
    c = db()
    try:
        eligible = c.execute(
            """
            SELECT COUNT(*)
            FROM conversation_reminders r
            JOIN conversations cv ON cv.id=r.conversation_id
            WHERE r.state='waiting_reminder' AND cv.status='open'
              AND COALESCE(cv.outcome, '') NOT IN (
                    'opt_out', 'closed_politely', 'abusive_message',
                    'not_ordered', 'refused', 'rto_confirmed', 'opted_out',
                    'closed', 'resolved', 'refuse', 'refusal',
                    'customer_refused', 'refused_service'
              )
              AND NOT EXISTS (
                    SELECT 1 FROM messages m
                    WHERE m.conversation_id=cv.id AND m.role='customer'
              )
            """
        ).fetchone()[0]
        counts = {
            "prepared": c.execute(
                "SELECT COUNT(*) FROM reminder_deliveries"
            ).fetchone()[0],
            "eligible": eligible,
        }
        for status in (
            "pending", "queued", "sending", "sent", "delivered",
            "failed", "uncertain", "not_configured",
        ):
            counts[status] = c.execute(
                "SELECT COUNT(*) FROM reminder_deliveries WHERE status=?",
                (status,),
            ).fetchone()[0]

        scheduler = c.execute(
            """
            SELECT last_run_at, last_error
            FROM reminder_scheduler_state WHERE id=1
            """
        ).fetchone()
        next_due = c.execute(
            """
            SELECT MIN(due_at)
            FROM conversation_reminders
            WHERE state IN ('waiting_reminder', 'waiting_reply')
              AND due_at IS NOT NULL
            """
        ).fetchone()[0]
        rows = c.execute(
            """
            SELECT d.conversation_id, cv.awb, d.status, d.attempts,
                   d.error_category, d.created_at, d.updated_at, d.delivered_at,
                   d.provider_accepted, cv.status AS conversation_status,
                   cv.outcome, r.state,
                   EXISTS (
                       SELECT 1 FROM messages m
                       WHERE m.conversation_id=cv.id AND m.role='customer'
                   ) AS customer_replied
            FROM reminder_deliveries d
            JOIN conversations cv ON cv.id=d.conversation_id
            JOIN conversation_reminders r ON r.conversation_id=d.conversation_id
            ORDER BY d.created_at DESC, d.conversation_id DESC
            LIMIT 100
            """
        ).fetchall()
        provider = reminder_provider_name()
        return {
            "counts": counts,
            "provider": provider or "not_configured",
            "provider_idempotent": bool(
                REMINDER_PROVIDER_IDEMPOTENT and provider
            ),
            "last_scheduler_run": (
                scheduler["last_run_at"] if scheduler else None
            ),
            "last_scheduler_error": (
                scheduler["last_error"] if scheduler else None
            ),
            "next_scheduled_reminder": next_due,
            "history": [
                {
                    "conversation_id": row["conversation_id"],
                    "awb": row["awb"],
                    "status": row["status"],
                    "attempts": row["attempts"],
                    "error_category": (
                        row["error_category"]
                        if isinstance(row["error_category"], str)
                        and re.fullmatch(
                            r"[A-Za-z0-9_-]{1,80}", row["error_category"]
                        )
                        else (
                            "provider_error"
                            if row["error_category"] is not None
                            else None
                        )
                    ),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "delivered_at": row["delivered_at"],
                    "can_retry": bool(
                        provider
                        and REMINDER_PROVIDER_IDEMPOTENT
                        and row["status"] == "uncertain"
                        and not row["provider_accepted"]
                        and row["attempts"] < REMINDER_MAX_ATTEMPTS
                        and row["conversation_status"] == "open"
                        and row["state"] == "waiting_reply"
                        and not row["customer_replied"]
                    ),
                }
                for row in rows
            ],
        }
    finally:
        c.close()


@router.post("/api/ops/reminders/{conversation_id}/retry")
async def ops_retry_reminder(
    conversation_id: str,
    operator=Depends(require_operator),
):
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        result = queue_safe_reminder_retry(c, conversation_id)
        if result == "not_found":
            raise HTTPException(404, "Reminder delivery not found")
        if result == "idempotency_not_configured":
            raise HTTPException(
                409,
                "Safe retry is unavailable without configured provider idempotency",
            )
        if result != "queued":
            raise HTTPException(
                409,
                "Reminder delivery is not in a safe retryable state",
            )
        c.commit()
        return {
            "conversation_id": conversation_id,
            "status": "pending",
            "retry_queued": True,
        }
    except HTTPException:
        c.rollback()
        raise
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


# --------------------------------------------------
# HUMAN TAKEOVER API
# --------------------------------------------------

@router.post("/api/ops/conversations/{conversation_id}/takeover")
async def human_takeover(
    conversation_id: str,
    operator=Depends(require_operator),
):
    c = db()

    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT awb, status FROM conversations WHERE id=?",
            (conversation_id,)
        ).fetchone()

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Conversation not found"
            )

        claim = c.execute(
            """
            SELECT lease_expires_at
            FROM conversation_processing_claims
            WHERE conversation_id=?
            """,
            (conversation_id,),
        ).fetchone()
        if claim and claim["lease_expires_at"] > time.time():
            raise HTTPException(
                status_code=409,
                detail="AI processing is in progress; retry takeover shortly.",
            )
        if claim:
            c.execute(
                "DELETE FROM conversation_processing_claims "
                "WHERE conversation_id=?",
                (conversation_id,),
            )

        if row["status"] == "needs_human":
            c.commit()
            return {
                "success": True,
                "conversation_id": conversation_id,
                "status": "needs_human"
            }

        if row["status"] != "open":
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot take over a conversation with status "
                    f"'{row['status']}'."
                )
            )

        awb = row["awb"]

        result = c.execute(
            """
            UPDATE conversations
            SET status='needs_human'
            WHERE id=? AND status='open'
            """,
            (conversation_id,)
        )
        if result.rowcount != 1:
            raise HTTPException(
                status_code=409,
                detail="Conversation status changed before takeover."
            )

        cancel_automated_reminder(
            c,
            conversation_id,
            reason="human_takeover",
        )

        c.execute(
            """
            INSERT INTO timeline (awb, event, detail, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                awb,
                "HUMAN_TAKEOVER",
                "Conversation assigned for human review.",
                datetime.now(timezone.utc).isoformat()
            )
        )

        c.commit()

    finally:
        if c.in_transaction:
            c.rollback()
        c.close()

    return {
        "success": True,
        "conversation_id": conversation_id,
        "status": "needs_human"
    }


@router.post("/api/ops/conversations/{conversation_id}/return-to-ai")
async def return_conversation_to_ai(
    conversation_id: str,
    operator=Depends(require_operator),
):
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT awb, status FROM conversations WHERE id=?",
            (conversation_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Conversation not found")
        claim = c.execute(
            """
            SELECT lease_expires_at
            FROM conversation_processing_claims
            WHERE conversation_id=?
            """,
            (conversation_id,),
        ).fetchone()
        if claim and claim["lease_expires_at"] > time.time():
            raise HTTPException(
                409,
                "AI processing is in progress; retry after it finishes.",
            )
        if claim:
            c.execute(
                "DELETE FROM conversation_processing_claims "
                "WHERE conversation_id=?",
                (conversation_id,),
            )
        if row["status"] != "needs_human":
            raise HTTPException(
                409,
                f"Cannot return conversation with status '{row['status']}' to AI.",
            )

        result = c.execute(
            """
            UPDATE conversations
            SET status='open'
            WHERE id=? AND status='needs_human'
            """,
            (conversation_id,),
        )
        if result.rowcount != 1:
            raise HTTPException(409, "Conversation status changed.")

        c.execute(
            """
            UPDATE conversation_reminders
            SET state='waiting_reminder',
                due_at=?,
                reminded_at=NULL,
                handed_off_at=NULL
            WHERE conversation_id=? AND state='cancelled'
              AND reminded_at IS NULL
            """,
            (time.time() + REMINDER_TIMEOUT_SECONDS, conversation_id),
        )
        c.execute(
            """
            INSERT INTO timeline (awb, event, detail, created_at)
            VALUES (?, 'RETURN_TO_AI', ?, ?)
            """,
            (
                row["awb"],
                "Conversation explicitly returned to AI.",
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        c.commit()
    except HTTPException:
        c.rollback()
        raise
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()

    return {
        "success": True,
        "conversation_id": conversation_id,
        "status": "open",
    }


# --------------------------------------------------
# DASHBOARD HTML
# --------------------------------------------------

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">

<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">

<title>Dellivery NDR Rescue - Operations</title>

<style>

* {
    box-sizing: border-box;
}

body {
    font-family: Arial, sans-serif;
    margin: 0;
    background: #f3f5f9;
    color: #202938;
}

header {
    background: #172554;
    color: white;
    padding: 22px;
}

header h1 {
    margin: 0;
}

main {
    padding: 22px;
}

.cards {
    display: grid;
    grid-template-columns: repeat(
        auto-fit,
        minmax(145px, 1fr)
    );
    gap: 14px;
}

.card {
    background: white;
    padding: 18px;
    border-radius: 10px;
    box-shadow: 0 2px 8px #0001;
}

.number {
    font-size: 27px;
    font-weight: bold;
    margin-top: 8px;
}

.controls {
    display: flex;
    gap: 10px;
    margin: 22px 0;
    flex-wrap: wrap;
}

input, select, button {
    padding: 11px;
    border: 1px solid #ccd2df;
    border-radius: 6px;
}

button {
    background: #1d4ed8;
    color: white;
    cursor: pointer;
    border: 0;
}

button:hover {
    background: #1e40af;
}

.panel {
    margin-top: 22px;
    background: white;
    padding: 18px;
    border-radius: 10px;
    box-shadow: 0 2px 8px #0001;
}

.table-wrap {
    overflow-x: auto;
}

table {
    width: 100%;
    border-collapse: collapse;
    background: white;
    min-width: 650px;
}

th, td {
    padding: 12px;
    border-bottom: 1px solid #e5e7eb;
    text-align: left;
    vertical-align: top;
}

th {
    background: #e8edf7;
}

#history {
    white-space: pre-wrap;
    line-height: 1.6;
}

.error {
    color: #b91c1c;
    padding: 10px;
}

.muted {
    color: #64748b;
    font-size: 13px;
}

.auth-overlay {
    position: fixed;
    inset: 0;
    z-index: 1000;
    background: rgba(15, 23, 42, 0.72);
    display: none;
    align-items: center;
    justify-content: center;
}

.auth-card {
    width: min(380px, calc(100% - 32px));
    background: white;
    border-radius: 12px;
    padding: 22px;
    box-shadow: 0 12px 40px #0004;
}

.auth-card input {
    width: 100%;
    margin: 8px 0;
}

.live-count {
    font-weight: bold;
    color: #1d4ed8;
    margin-bottom: 12px;
}

</style>
</head>

<body>

<div class="auth-overlay" id="authOverlay">
    <div class="auth-card">
        <h2>Operator Login</h2>
        <input id="operatorUsername" autocomplete="username" placeholder="Username">
        <input id="operatorPassword" type="password" autocomplete="current-password" placeholder="Password">
        <div id="authError" class="error"></div>
        <button id="loginBtn">Login</button>
    </div>
</div>

<header>
    <h1>Dellivery NDR Rescue</h1>
    <p>Operations Control Dashboard</p>
    <button id="logoutBtn" style="display:none; background:#334155;">Logout</button>
</header>

<main>

    <div id="metricsError" class="error" role="alert" aria-live="polite"></div>

    <div class="cards">

        <div class="card">
            Total Shipments
            <div class="number" id="total">0</div>
        </div>

        <div class="card">
            Conversation Records
            <div class="number" id="totalConversations">0</div>
        </div>

        <div class="card">
            Open
            <div class="number" id="open">0</div>
        </div>

        <div class="card">
            Needs Human
            <div class="number" id="human">0</div>
        </div>

        <div class="card">
            Resolved
            <div class="number" id="resolved">0</div>
        </div>

        <div class="card">
            Opted Out
            <div class="number" id="optedOut">0</div>
        </div>

        <div class="card">
            Rescued
            <div class="number" id="rescued">0</div>
        </div>

        <div class="card">
            RTO Confirmed
            <div class="number" id="rto">0</div>
        </div>

        <div class="card">
            Estimated Avoided RTO Cost
            <div class="number" id="rescueCost">0</div>
            <small id="rescueCostDetail" class="muted">
                0 qualifying shipments; estimate only
            </small>
        </div>

    </div>


    <!-- LIVE NDR SECTION -->

    <div class="panel">

        <h2>Live NDR Shipments</h2>

        <p class="muted">
            Live open NDR records fetched from TMS.
        </p>

        <div class="controls">

            <input
                id="liveSearch"
                placeholder="Search AWB, Brand or Reason"
            >

            <button id="liveRefreshBtn">
                Refresh Live NDR
            </button>

        </div>

        <div class="live-count" id="liveCount">
            Loading live NDR...
        </div>

        <div class="table-wrap">

            <table>

                <thead>
                    <tr>
                        <th>NDR ID</th>
                        <th>AWB</th>
                        <th>Brand</th>
                        <th>Failure Reason</th>
                        <th>Courier Remark</th>
                        <th>Language</th>
                    </tr>
                </thead>

                <tbody id="liveRows">

                    <tr>
                        <td colspan="6">Loading live NDR...</td>
                    </tr>

                </tbody>

            </table>

        </div>

    </div>


    <!-- WRITE RECONCILIATION -->

    <div class="panel">
        <h2>Write Reconciliation</h2>
        <p class="muted">
            Safe operator view of pending, confirmed, failed and uncertain TMS writes.
        </p>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>AWB</th>
                        <th>Action</th>
                        <th>Status</th>
                        <th>Error</th>
                        <th>Updated</th>
                        <th>Idempotency Reference</th>
                    </tr>
                </thead>
                <tbody id="reconciliationRows">
                    <tr><td colspan="6">Loading write reconciliation...</td></tr>
                </tbody>
            </table>
        </div>
    </div>


    <div class="panel" id="reminderAutomation">
        <div class="controls" style="justify-content:space-between;align-items:center">
            <div>
                <h2>Reminder Automation</h2>
                <div id="reminderProviderStatus" class="muted">
                    Loading provider status...
                </div>
                <div id="reminderSchedulerStatus" class="muted"></div>
            </div>
            <button id="reminderRefreshBtn" type="button">
                Refresh Reminder Status
            </button>
        </div>
        <div class="cards" id="reminderCards" aria-live="polite">
            <div class="card">Loading reminder status...</div>
        </div>
        <h3>Reminder History</h3>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>AWB</th>
                        <th>Conversation</th>
                        <th>Status</th>
                        <th>Attempts</th>
                        <th>Failure reason</th>
                        <th>Updated</th>
                        <th>Action</th>
                    </tr>
                </thead>
                <tbody id="reminderRows">
                    <tr><td colspan="7">Loading reminder history...</td></tr>
                </tbody>
            </table>
        </div>
    </div>


    <!-- CONVERSATION FILTERS -->

    <div class="controls">

        <input
            id="search"
            placeholder="Search AWB"
        >

        <select id="status">

            <option value="all">All Status</option>
            <option value="open">Open</option>
            <option value="needs_human">Needs Human</option>
            <option value="closed">Closed</option>
            <option value="resolved">Resolved</option>
            <option value="opted_out">Opted Out</option>

        </select>

        <button id="refreshBtn">
            Refresh Conversations
        </button>

    </div>


    <!-- CONVERSATIONS -->

    <div class="panel">

        <h2>NDR Conversations</h2>
        <div id="conversationsError" class="error" role="alert" aria-live="polite"></div>

        <div class="table-wrap">

            <table>

                <thead>
                    <tr>
                        <th>AWB</th>
                        <th>Conversation ID</th>
                        <th>Record</th>
                        <th>Status</th>
                        <th>Language</th>
                        <th>Outcome</th>
                        <th>Messages</th>
                        <th>Created</th>
                        <th>Action</th>
                    </tr>
                </thead>

                <tbody id="rows">

                    <tr>
                        <td colspan="9">Loading...</td>
                    </tr>

                </tbody>

            </table>

        </div>

    </div>


    <!-- CONVERSATION HISTORY -->

    <div class="panel" id="detail" hidden>

        <h2>Conversation History</h2>

        <div id="historySummary" class="muted"></div>
        <div id="history"></div>
        <h3>Local Ops Activity</h3>
        <div id="opsActivity">Select a conversation to load activity.</div>
        <h3>TMS Shipment Timeline</h3>
        <button id="timelineRefreshBtn" type="button" disabled>
            Refresh Timeline
        </button>
        <div id="shipmentTimeline" aria-live="polite">
            Select a conversation to load timeline.
        </div>

    </div>

</main>


<script>

const el = (id) => document.getElementById(id);


function safe(value) {

    return String(value ?? "").replace(
        /[&<>"']/g,
        ch => ({
            "&": "&amp;",
            "<": "&lt;",
            ">": "&gt;",
            '"': "&quot;",
            "'": "&#39;"
        })[ch]
    );

}


async function getJSON(url, options = {}) {
    let response;
    const token = sessionStorage.getItem("operatorToken");
    options.headers = Object.assign(
        {},
        options.headers || {},
        token ? {"Authorization": "Bearer " + token} : {}
    );

    try {
        response = await fetch(url, options);
    } catch (error) {
        if (error && error.name === "AbortError") {
            throw error;
        }
        throw new Error("Unable to connect to the server");
    }

    const text = await response.text();
    let data = {};

    if (text) {
        try {
            data = JSON.parse(text);
        } catch (error) {
            if (!response.ok) {
                throw new Error("Request failed: " + response.status);
            }
            throw new Error("Server returned an invalid response");
        }
    }

    if (!response.ok) {
        if (response.status === 401 || response.status === 403) {
            sessionStorage.removeItem("operatorToken");
            el("logoutBtn").style.display = "none";
            showLogin();
        }
        throw new Error(
            data.detail || "Request failed: " + response.status
        );
    }

    return data;
}


function showLogin() {
    el("authOverlay").style.display = "flex";
    el("authError").textContent = "";
}


function hideLogin() {
    el("authOverlay").style.display = "none";
}


async function loginOperator() {
    el("authError").textContent = "";
    const username = el("operatorUsername").value.trim();
    const password = el("operatorPassword").value;
    if (!username || !password) {
        el("authError").textContent = "Username and password are required.";
        return;
    }

    try {
        const response = await fetch("/api/auth/login", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({username, password})
        });
        const data = await response.json();
        if (!response.ok) {
            throw new Error(data.detail || "Login failed");
        }
        sessionStorage.setItem("operatorToken", data.access_token);
        el("operatorPassword").value = "";
        el("logoutBtn").style.display = "";
        hideLogin();
        await loadAll();
    } catch (error) {
        el("authError").textContent = error.message;
    }
}


async function logoutOperator() {
    try {
        await getJSON("/api/auth/logout", {method: "POST"});
    } catch (error) {
        // Local logout is still safe for bearer-token storage.
    }
    sessionStorage.removeItem("operatorToken");
    el("logoutBtn").style.display = "none";
    showLogin();
}


// --------------------------------------------------
// LOAD METRICS
// --------------------------------------------------

let metricsRequestSequence = 0;
let activeMetricsController = null;

async function loadMetrics() {
    const requestId = ++metricsRequestSequence;
    if (activeMetricsController) {
        activeMetricsController.abort();
    }
    const controller = new AbortController();
    activeMetricsController = controller;
    const timeout = setTimeout(() => controller.abort(), 15000);
    const countFormatter = new Intl.NumberFormat("en-IN", {
        maximumFractionDigits: 0
    });
    const currencyFormatter = new Intl.NumberFormat("en-IN", {
        style: "currency",
        currency: "INR",
        minimumFractionDigits: 0,
        maximumFractionDigits: 2
    });

    el("metricsError").textContent = "";
    try {
        const d = await getJSON(
            "/api/ops/metrics",
            {signal: controller.signal}
        );
        if (requestId !== metricsRequestSequence) return;

        const displayCount = value => {
            const number = Number(value ?? 0);
            return Number.isFinite(number) ? countFormatter.format(number) : "—";
        };
        el("total").textContent =
            displayCount(d.total_shipments ?? d.total);
        el("totalConversations").textContent =
            displayCount(d.total_conversations ?? d.conversation_count);
        el("open").textContent = displayCount(d.open);
        el("human").textContent = displayCount(d.needs_human);
        el("resolved").textContent = displayCount(d.resolved);
        el("optedOut").textContent = displayCount(d.opted_out);
        el("rescued").textContent = displayCount(d.rescued);
        el("rto").textContent = displayCount(d.rto_confirmed);

        const cost = Number(d.estimated_rescue_cost ?? 0);
        const costPerShipment = Number(d.rescue_cost_per_shipment ?? 175);
        const qualifyingShipments = Number(
            d.qualifying_rescued_shipments ?? d.rescued ?? 0
        );
        el("rescueCost").textContent = Number.isFinite(cost)
            ? currencyFormatter.format(cost)
            : "—";
        el("rescueCostDetail").textContent =
            `${displayCount(qualifyingShipments)} qualifying shipment(s) × ` +
            `${currencyFormatter.format(costPerShipment)}. Estimate only; ` +
            "not actual profit or confirmed savings.";
    } catch (error) {
        if (requestId !== metricsRequestSequence) return;
        [
            "total", "totalConversations", "open", "human", "resolved",
            "optedOut", "rescued", "rto", "rescueCost"
        ].forEach(id => {
            el(id).textContent = "—";
        });
        el("rescueCostDetail").textContent = "";
        el("metricsError").textContent =
            error && error.name === "AbortError"
                ? "Dashboard metrics timed out. Refresh to retry."
                : "Dashboard metrics could not be loaded: " +
                  (error.message || "Please refresh to retry.");
    } finally {
        clearTimeout(timeout);
        if (activeMetricsController === controller) {
            activeMetricsController = null;
        }
    }
}


// --------------------------------------------------
// LOAD LIVE NDR
// --------------------------------------------------

let liveNdrData = [];
let liveNdrWarning = null;


function getField(item, names) {

    for (const name of names) {

        if (
            item[name] !== undefined &&
            item[name] !== null &&
            item[name] !== ""
        ) {
            return item[name];
        }

    }

    return "-";

}


function renderLiveNdr() {

    const tbody = el("liveRows");
    const search = el("liveSearch").value
        .trim()
        .toLowerCase();

    const filtered = liveNdrData.filter(item => {

        const searchable = [
            getField(item, ["ndr_id", "id"]),
            getField(item, ["awb", "awb_number"]),
            getField(item, ["brand", "brand_name"]),
            getField(item, ["reason_code", "reason"]),
            getField(item, ["courier_remark", "courier_remarks", "remark"]),
            getField(item, ["language"])
        ].join(" ").toLowerCase();

        return searchable.includes(search);

    });

    tbody.innerHTML = "";

    el("liveCount").textContent =
        (liveNdrWarning ? "Partial live data: " + liveNdrWarning + " — " : "") +
        "Showing " + filtered.length +
        " of " + liveNdrData.length + " live NDR records";


    if (filtered.length === 0) {

        tbody.innerHTML =
            '<tr><td colspan="6">No live NDR records found</td></tr>';

        return;

    }


    for (const item of filtered) {

        const tr = document.createElement("tr");

        const values = [
            getField(item, ["ndr_id", "id"]),
            getField(item, ["awb", "awb_number"]),
            getField(item, ["brand", "brand_name"]),
            getField(item, ["reason_code", "reason"]),
            getField(item, ["courier_remark", "courier_remarks", "remark"]),
            getField(item, ["language"])
        ];

        for (const value of values) {

            const td = document.createElement("td");
            td.textContent = String(value);
            tr.appendChild(td);

        }

        tbody.appendChild(tr);

    }

}


async function loadLiveNdr() {
    const button = el("liveRefreshBtn");
    if (button.disabled) return;
    button.disabled = true;
    liveNdrWarning = null;

    el("liveRows").innerHTML =
        '<tr><td colspan="6">Loading live NDR...</td></tr>';

    el("liveCount").textContent =
        "Connecting to TMS...";

    try {
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 180000);
        let d;
        try {
            d = await getJSON("/api/ops/live-ndr", {signal: controller.signal});
        } finally {
            clearTimeout(timeout);
        }

        liveNdrData = Array.isArray(d.ndr) ? d.ndr : [];
        liveNdrWarning = d.warning || null;

        if (d.warning) {
            el("liveCount").textContent =
                "Partial live data: " + d.warning +
                " (" + (d.fetched || liveNdrData.length) + " records)";
        }

        renderLiveNdr();

    } catch (error) {

        liveNdrData = [];

        el("liveCount").textContent =
            "Live NDR could not be loaded";

        el("liveRows").innerHTML =
            '<tr><td colspan="6" class="error">' +
            safe(error.name === "AbortError"
                ? "Live NDR timed out after 180 seconds. Use Refresh to retry."
                : error.message) +
            '</td></tr>';

    } finally {
        button.disabled = false;
    }

}


// --------------------------------------------------
// LOAD CONVERSATIONS
// --------------------------------------------------

let rowsRequestSequence = 0;
let activeRowsController = null;

async function loadRows() {
    const requestId = ++rowsRequestSequence;
    if (activeRowsController) {
        activeRowsController.abort();
    }
    const controller = new AbortController();
    activeRowsController = controller;
    const timeout = setTimeout(() => controller.abort(), 15000);
    const status = encodeURIComponent(el("status").value);
    const q = encodeURIComponent(el("search").value);
    const tbody = el("rows");
    const errorElement = el("conversationsError");
    tbody.innerHTML = '<tr><td colspan="9">Loading...</td></tr>';
    errorElement.textContent = "";

    let d;
    try {
        d = await getJSON(
            `/api/ops/conversations?status=${status}&q=${q}`,
            {signal: controller.signal}
        );
    } catch (error) {
        if (requestId !== rowsRequestSequence) return;
        tbody.innerHTML =
            '<tr><td colspan="9">Unable to load conversations</td></tr>';
        errorElement.textContent =
            error && error.name === "AbortError"
                ? "Conversation refresh timed out. Try again."
                : "Conversations could not be loaded: " +
                  (error.message || "Please retry.");
        return;
    } finally {
        clearTimeout(timeout);
        if (activeRowsController === controller) {
            activeRowsController = null;
        }
    }
    if (requestId !== rowsRequestSequence) return;

    tbody.innerHTML = "";
    if (!Array.isArray(d.conversations) || d.conversations.length === 0) {
        tbody.innerHTML =
            '<tr><td colspan="9">No conversations found</td></tr>';
        return;
    }

    const seenAwbs = new Set();

    function outcomeLabel(outcome) {
        if (!outcome) return "-";
        if (typeof outcome === "string") {
            if (outcome.trim().startsWith("{")) {
                try {
                    const parsed = JSON.parse(outcome);
                    outcome = parsed.action || parsed.outcome || parsed;
                } catch (error) {
                    return "-";
                }
            }
        }
        const labels = {
            address_collect: "Address collection in progress",
            address_confirm: "Address awaiting confirmation",
            reattempt: "Reattempt awaiting confirmation",
            prepaid: "Prepaid conversion awaiting confirmation",
            rto_confirm: "RTO awaiting explicit confirmation",
            reattempt_scheduled: "Reattempt scheduled",
            address_updated: "Address updated",
            prepaid_updated: "Prepaid preference updated",
            rto_confirmed: "RTO confirmed",
            opted_out: "Opted out",
            opt_out: "Opted out",
            closed_politely: "Closed politely",
            abusive_message: "Closed after abuse",
            not_ordered: "Not ordered - human review",
            rto_confirmation_uncertain: "RTO confirmation uncertain",
            unrecognized_delivery_request: "Unrecognized request",
        };
        return labels[outcome] || safe(outcome);
    }

    for (const item of d.conversations) {
        const normalizedAwb = String(item.awb || "").trim().toUpperCase();
        const isLatest = !seenAwbs.has(normalizedAwb);
        seenAwbs.add(normalizedAwb);

        const tr = document.createElement("tr");

        const statusLabel =
            item.status === "needs_human"
                ? "Needs Human - AI paused"
                : item.status === "open"
                    ? "Open - AI running"
                    : safe(item.status);

        tr.innerHTML = `
            <td>${safe(item.awb)}</td>
            <td>${safe(item.id)}</td>
            <td>${isLatest ? "LATEST" : "PREVIOUS"}</td>
            <td>${statusLabel}</td>
            <td>${safe(item.language)}</td>
            <td>${outcomeLabel(item.outcome)}</td>
            <td>${safe(item.message_count)}</td>
            <td>${safe(item.created_at)}</td>
            <td></td>
        `;

        const actionCell = tr.lastElementChild;

        const viewButton = document.createElement("button");
        viewButton.textContent = "View";
        viewButton.style.marginRight = "8px";
        viewButton.addEventListener(
            "click",
            event => showHistory(item.id, event.currentTarget)
        );

        actionCell.appendChild(viewButton);

        const historyButton = document.createElement("button");
        historyButton.textContent = "History";
        historyButton.style.marginRight = "8px";
        historyButton.addEventListener(
            "click",
            event => showShipmentHistory(item.awb, event.currentTarget)
        );
        actionCell.appendChild(historyButton);

        if (item.status === "open") {
            const takeoverButton = document.createElement("button");
            takeoverButton.textContent = "Takeover";
            takeoverButton.addEventListener(
                "click",
                event => takeover(item.id, event.currentTarget)
            );
            actionCell.appendChild(takeoverButton);
        } else if (item.status === "needs_human") {
            const returnButton = document.createElement("button");
            returnButton.textContent = "Return to AI";
            returnButton.addEventListener(
                "click",
                event => returnToAi(item.id, event.currentTarget)
            );
            actionCell.appendChild(returnButton);
        }
        tbody.appendChild(tr);
    }
}


// --------------------------------------------------
// VIEW CONVERSATION HISTORY AND TMS TIMELINE
// --------------------------------------------------

let historyLoadSequence = 0;
let timelineRequestSequence = 0;
let currentHistoryConversationId = null;
let activeTimelineController = null;

function timelineEventLabel(value) {
    return String(value || "Unknown event")
        .replace(/[_-]+/g, " ")
        .toLowerCase()
        .replace(/\b[a-z]/g, letter => letter.toUpperCase());
}

function timelineTimestamp(value) {
    if (!value) return "-";
    const timestamp = Date.parse(value);
    return Number.isNaN(timestamp)
        ? String(value)
        : new Date(timestamp).toLocaleString();
}

function renderShipmentTimeline(data) {
    const container = el("shipmentTimeline");
    const warning = data.warning
        ? `<p class="error">${safe(data.warning)}</p>`
        : "";
    const seen = new Set();
    const events = (Array.isArray(data.timeline) ? data.timeline : [])
        .filter(item => item && typeof item === "object")
        .filter(item => {
            const key = JSON.stringify([
                item.source || data.source || "",
                item.at || "",
                item.event || "",
                item.detail || "",
                item.action || "",
                item.status || "",
            ]);
            if (seen.has(key)) return false;
            seen.add(key);
            return true;
        })
        .sort((left, right) => {
            const leftAt = Date.parse(left.at || "");
            const rightAt = Date.parse(right.at || "");
            if (Number.isNaN(leftAt)) return Number.isNaN(rightAt) ? 0 : 1;
            if (Number.isNaN(rightAt)) return -1;
            return leftAt - rightAt;
        });

    if (!events.length) {
        const source = String(data.source || "LOCAL").toUpperCase();
        container.innerHTML = warning +
            `<div>No shipment timeline events found (${safe(source)}).</div>`;
        return;
    }

    container.innerHTML = warning + events.map(item => {
        const source = item.source || data.source || "LOCAL";
        const state = [
            item.action ? "Action: " + timelineEventLabel(item.action) : "",
            item.status ? "Status: " + timelineEventLabel(item.status) : "",
        ].filter(Boolean).join(" | ");
        return `
            <div style="border:1px solid #e5e7eb;border-radius:8px;padding:10px;margin:8px 0;">
                <div><strong>${safe(timelineEventLabel(item.event))}</strong>
                    <span class="muted">[${safe(source)}]</span></div>
                <div class="muted">${safe(timelineTimestamp(item.at))}</div>
                ${state ? `<div>${safe(state)}</div>` : ""}
                <div>${safe(item.detail || "-")}</div>
            </div>
        `;
    }).join("");
}

async function loadShipmentTimeline(conversationId, historySequence) {
    const requestSequence = ++timelineRequestSequence;
    if (activeTimelineController) {
        activeTimelineController.abort();
    }
    const controller = new AbortController();
    activeTimelineController = controller;
    const refreshButton = el("timelineRefreshBtn");
    refreshButton.disabled = true;
    el("shipmentTimeline").textContent = "Loading shipment timeline...";
    const timeout = setTimeout(() => controller.abort(), 20000);

    try {
        const data = await getJSON(
            "/api/ops/conversations/" +
            encodeURIComponent(conversationId) + "/timeline",
            {signal: controller.signal}
        );
        if (
            requestSequence !== timelineRequestSequence ||
            historySequence !== historyLoadSequence
        ) {
            return;
        }
        renderShipmentTimeline(data);
    } catch (error) {
        if (
            requestSequence !== timelineRequestSequence ||
            historySequence !== historyLoadSequence
        ) {
            return;
        }
        const reason = error.name === "AbortError"
            ? "Timeline request timed out. Use Refresh Timeline to retry."
            : "Timeline unavailable: " + error.message;
        el("shipmentTimeline").innerHTML =
            `<p class="error">${safe(reason)}</p>`;
    } finally {
        clearTimeout(timeout);
        if (requestSequence === timelineRequestSequence) {
            activeTimelineController = null;
            refreshButton.disabled = !currentHistoryConversationId;
        }
    }
}

async function refreshShipmentTimeline() {
    if (!currentHistoryConversationId) return;
    const historySequence = ++historyLoadSequence;
    await loadShipmentTimeline(
        currentHistoryConversationId,
        historySequence
    );
}

async function showShipmentHistory(awb, button) {
    const historySequence = ++historyLoadSequence;
    currentHistoryConversationId = null;
    if (activeTimelineController) {
        activeTimelineController.abort();
    }
    const detail = el("detail");
    detail.hidden = false;
    el("historySummary").textContent = "Loading conversation history...";
    el("history").textContent = "";
    el("opsActivity").textContent =
        "Select a historical record to inspect its activity.";
    el("shipmentTimeline").textContent =
        "Select a historical record to inspect its timeline.";
    el("timelineRefreshBtn").disabled = true;
    if (button) button.disabled = true;
    try {
        const d = await getJSON(
            "/api/ops/shipments/" +
            encodeURIComponent(awb) +
            "/conversations"
        );
        if (historySequence !== historyLoadSequence) return;
        const records = d.conversations || [];
        el("historySummary").textContent =
            "All conversation records for AWB " + (d.awb || awb);
        el("history").textContent = records.length
            ? records.map((item, index) =>
                (index === 0 ? "LATEST " : "PREVIOUS ") +
                (item.created_at || "") + " | " +
                item.id + " | " +
                item.status + " | " +
                (item.language || "-") + " | " +
                (item.message_count || 0) + " messages | " +
                (item.outcome || "-")
              ).join("\\n")
            : "No historical conversations found.";
        detail.scrollIntoView({behavior: "smooth"});
    } catch (error) {
        if (historySequence !== historyLoadSequence) return;
        el("historySummary").textContent = "Conversation history unavailable.";
        el("history").textContent = error.message || "Please retry.";
    } finally {
        if (button) button.disabled = false;
    }
}

async function showHistory(id, button) {
    const historySequence = ++historyLoadSequence;
    currentHistoryConversationId = id;
    if (activeTimelineController) {
        activeTimelineController.abort();
    }
    el("detail").hidden = false;
    el("historySummary").textContent = "Loading conversation details...";
    el("history").textContent = "Loading conversation history...";
    el("opsActivity").textContent = "Loading ops activity...";
    el("shipmentTimeline").textContent = "Loading shipment timeline...";
    if (button) button.disabled = true;
    const timelinePromise = loadShipmentTimeline(id, historySequence);

    try {
        const d = await getJSON(
            "/api/ops/conversations/" +
            encodeURIComponent(id) + "/history"
        );
        if (historySequence !== historyLoadSequence) return;

        const conversation = d.conversation || {};
        el("historySummary").textContent = [
            "AWB " + (conversation.awb || "-"),
            "Conversation " + (conversation.id || id),
            "Status " + (conversation.status || "-"),
            "Language " + (conversation.language || "-"),
            "Outcome " + (conversation.outcome || "-"),
        ].join(" | ");
        el("history").textContent = (d.messages || [])
            .map(m =>
                "[" + timelineTimestamp(m.created_at) + "] " +
                (m.actor || "System") + ": " + (m.text || "")
            )
            .join("\\n\\n");
        if (!(d.messages || []).length) {
            el("history").textContent = "No messages found for this conversation.";
        }

        try {
            const activityData = await getJSON(
                "/api/ops/conversations/" +
                encodeURIComponent(id) + "/activity"
            );
            if (historySequence !== historyLoadSequence) return;

            const activity = activityData.activity || [];
            if (!activity.length) {
                el("opsActivity").textContent = "No local ops activity found.";
            } else {
                el("opsActivity").innerHTML = activity.map(item => `
                    <div style="border:1px solid #e5e7eb;border-radius:8px;padding:10px;margin:8px 0;">
                        <div><strong>${safe(item.actor || "System")}: ${safe(timelineEventLabel(item.event))}</strong>
                            <span class="muted">[${safe(item.confirmation || item.source || "LOCAL")}]</span></div>
                        <div class="muted">${safe(item.at || "-")}</div>
                        ${item.status ? `<div>Status: ${safe(item.status)}</div>` : ""}
                        <div>${safe(item.detail || "-")}</div>
                    </div>
                `).join("");
            }
        } catch (activityError) {
            el("opsActivity").textContent =
                "Ops activity unavailable: " + activityError.message;
        }

        if (historySequence !== historyLoadSequence) return;
        await timelinePromise;
        el("detail").scrollIntoView({behavior: "smooth"});

    } catch (error) {
        if (historySequence !== historyLoadSequence) return;
        el("historySummary").textContent = "Conversation history unavailable.";
        el("history").textContent =
            "Conversation history unavailable: " + error.message;
        el("opsActivity").textContent =
            "Local ops activity unavailable.";
    } finally {
        if (button) button.disabled = false;
    }
}


// --------------------------------------------------
// HUMAN TAKEOVER
// --------------------------------------------------

async function takeover(id, button) {

    if (!confirm(
        "Assign this conversation for human review?"
    )) {
        return;
    }

    if (button) button.disabled = true;

    try {

        await getJSON(
            "/api/ops/conversations/" +
            encodeURIComponent(id) +
            "/takeover",
            {
                method: "POST"
            }
        );

        alert("Human takeover recorded");

        await loadAll();

    } catch (error) {

        alert("Takeover failed: " + error.message);

    } finally {
        if (button) button.disabled = false;
    }

}


async function returnToAi(id, button) {
    if (!confirm("Explicitly return this conversation to AI?")) {
        return;
    }

    try {
        await getJSON(
            "/api/ops/conversations/" +
            encodeURIComponent(id) +
            "/return-to-ai",
            {method: "POST"}
        );
        alert("Conversation returned to AI");
        await loadAll();
    } catch (error) {
        alert("Return-to-AI failed: " + error.message);
    } finally {
        if (button) button.disabled = false;
    }
}


async function loadWriteReconciliation() {
    const tbody = el("reconciliationRows");
    tbody.innerHTML =
        '<tr><td colspan="6">Loading write reconciliation...</td></tr>';

    try {
        const d = await getJSON("/api/ops/write-reconciliation");
        const writes = Array.isArray(d.writes) ? d.writes : [];
        if (!writes.length) {
            tbody.innerHTML =
                '<tr><td colspan="6">No write reconciliation records found</td></tr>';
            return;
        }
        tbody.innerHTML = "";
        for (const item of writes) {
            const tr = document.createElement("tr");
            const values = [
                item.awb,
                item.action,
                item.status,
                item.error_category || "-",
                item.updated_at || item.created_at || "-",
                item.idempotency_key
            ];
            for (const value of values) {
                const td = document.createElement("td");
                td.textContent = String(value);
                tr.appendChild(td);
            }
            tbody.appendChild(tr);
        }
    } catch (error) {
        tbody.innerHTML =
            '<tr><td colspan="6" class="error">Write reconciliation unavailable: ' +
            safe(error.message) + '</td></tr>';
    }
}


async function loadReminderStatus() {
    const cards = el("reminderCards");
    const rows = el("reminderRows");
    cards.innerHTML = '<div class="card">Loading reminder status...</div>';
    rows.innerHTML =
        '<tr><td colspan="7">Loading reminder history...</td></tr>';
    try {
        const data = await getJSON("/api/ops/reminders");
        const counts = data.counts || {};
        const labels = [
            ["Eligible", "eligible"],
            ["Prepared", "prepared"],
            ["Pending retry", "pending"],
            ["Queued", "queued"],
            ["Sending", "sending"],
            ["Sent", "sent"],
            ["Delivered", "delivered"],
            ["Failed", "failed"],
            ["Uncertain", "uncertain"],
            ["Not configured", "not_configured"],
        ];
        cards.innerHTML = "";
        for (const [label, key] of labels) {
            const card = document.createElement("div");
            card.className = "card";
            card.textContent = label + ": " + String(counts[key] ?? 0);
            cards.appendChild(card);
        }
        el("reminderProviderStatus").textContent =
            "Provider: " + (data.provider === "mock" ? "MOCK (Development/Test - no real messages sent)" : String(data.provider || "Not configured")) +
            " | Provider idempotency: " +
            (data.provider_idempotent ? "enabled" : "not verified/configured");
        const scheduler = data.last_scheduler_run
            ? new Date(data.last_scheduler_run).toLocaleString()
            : "No scheduler run recorded";
        const next = data.next_scheduled_reminder == null
            ? "Not scheduled"
            : new Date(Number(data.next_scheduled_reminder) * 1000)
                .toLocaleString();
        el("reminderSchedulerStatus").textContent =
            "Last scheduler run: " + scheduler +
            " | Next scheduled reminder: " + next +
            (data.last_scheduler_error
                ? " | Last scheduler error type: " +
                    String(data.last_scheduler_error)
                : "");

        const history = Array.isArray(data.history) ? data.history : [];
        const statusLabels = {
            pending: "Pending retry",
            queued: "Queued",
            sending: "Sending",
            sent: "Sent (delivery unconfirmed)",
            delivered: "Delivered",
            failed: "Failed",
            uncertain: "Uncertain",
            not_configured: "Not configured",
            cancelled: "Cancelled",
        };
        const errorLabels = {
            provider_unconfigured: "Provider not configured",
            provider_timeout: "Provider timed out",
            provider_network_outcome_unknown: "Network outcome unknown",
            provider_5xx: "Provider server error; outcome uncertain",
            rate_limited: "Provider rate limited; retry scheduled",
            retry_limit_exhausted: "Retry limit reached",
            process_restart_before_confirmation:
                "Restart interrupted delivery; outcome uncertain",
            provider_response_lost: "Provider response could not be stored",
        };
        if (!history.length) {
            rows.innerHTML =
                '<tr><td colspan="7">No reminder history found</td></tr>';
            return;
        }
        rows.innerHTML = "";
        for (const item of history) {
            const tr = document.createElement("tr");
            const values = [
                item.awb || "-",
                item.conversation_id || "-",
                statusLabels[item.status] || item.status || "-",
                item.attempts ?? 0,
                errorLabels[item.error_category] || item.error_category || "-",
                item.updated_at || item.created_at || "-",
            ];
            for (const value of values) {
                const td = document.createElement("td");
                td.textContent = String(value);
                tr.appendChild(td);
            }
            const action = document.createElement("td");
            if (item.can_retry) {
                const button = document.createElement("button");
                button.type = "button";
                button.textContent = "Safe retry (idempotent)";
                button.addEventListener("click", () => {
                    queueReminderRetry(item.conversation_id);
                });
                action.appendChild(button);
            } else {
                action.textContent = "-";
            }
            tr.appendChild(action);
            rows.appendChild(tr);
        }
    } catch (error) {
        cards.innerHTML =
            '<div class="card error">Reminder status unavailable: ' +
            safe(error.message) + '</div>';
        rows.innerHTML =
            '<tr><td colspan="7" class="error">Reminder history unavailable: ' +
            safe(error.message) + '</td></tr>';
        el("reminderProviderStatus").textContent =
            "Provider and scheduler status unavailable";
    }
}


async function queueReminderRetry(conversationId) {
    const confirmed = confirm(
        "Queue a retry with the same key? This is allowed only when the provider's idempotency is configured."
    );
    if (!confirmed) return;
    try {
        await getJSON(
            "/api/ops/reminders/" +
            encodeURIComponent(conversationId) + "/retry",
            {method: "POST"}
        );
        await loadReminderStatus();
    } catch (error) {
        alert("Safe reminder retry was not queued: " + error.message);
    }
}


// --------------------------------------------------
// LOAD EVERYTHING
// --------------------------------------------------

let dashboardRefreshInProgress = false;

async function loadAll() {
    if (dashboardRefreshInProgress) return;
    dashboardRefreshInProgress = true;
    const refreshButton = el("refreshBtn");
    refreshButton.disabled = true;
    refreshButton.textContent = "Refreshing...";
    el("rows").innerHTML =
        '<tr><td colspan="9">Loading...</td></tr>';
    try {
        loadLiveNdr();
        await Promise.all([
            loadMetrics(),
            loadRows(),
            loadWriteReconciliation(),
            loadReminderStatus()
        ].map(p => p.catch(error => {
            console.error("Dashboard loading error:", error);
        })));
    } finally {
        dashboardRefreshInProgress = false;
        refreshButton.disabled = false;
        refreshButton.textContent = "Refresh Conversations";
    }
}


// --------------------------------------------------
// EVENTS
// --------------------------------------------------

el("refreshBtn").addEventListener(
    "click",
    loadAll
);

el("liveRefreshBtn").addEventListener(
    "click",
    loadLiveNdr
);

el("reminderRefreshBtn").addEventListener(
    "click",
    loadReminderStatus
);

el("timelineRefreshBtn").addEventListener(
    "click",
    refreshShipmentTimeline
);

el("liveSearch").addEventListener(
    "input",
    renderLiveNdr
);

el("status").addEventListener(
    "change",
    loadRows
);

el("search").addEventListener(
    "input",
    loadRows
);

el("loginBtn").addEventListener("click", loginOperator);
el("operatorPassword").addEventListener("keydown", event => {
    if (event.key === "Enter") loginOperator();
});
el("logoutBtn").addEventListener("click", logoutOperator);


// INITIAL LOAD

if (sessionStorage.getItem("operatorToken")) {
    el("logoutBtn").style.display = "";
}
loadAll();

</script>

</body>
</html>
"""
