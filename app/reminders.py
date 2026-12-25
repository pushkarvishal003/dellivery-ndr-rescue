import asyncio
import email.utils
import hashlib
import logging
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from .config import (
    ENVIRONMENT,
    REMINDER_BATCH_SIZE,
    REMINDER_MAX_ATTEMPTS,
    REMINDER_POLL_INTERVAL_SECONDS,
    REMINDER_PROVIDER_IDEMPOTENT,
    REMINDER_RATE_LIMIT_RETRY_SECONDS,
    REMINDER_PROVIDER,
    REMINDER_PROVIDER_WEBHOOK_URL,
    REMINDER_PROVIDER_API_KEY,
    REMINDER_TIMEOUT_SECONDS,
    get_brand_config,
)
from .security import mask_pii
from .store import db


ACTIVE_STATES = ("waiting_reminder", "waiting_reply")
TERMINAL_OUTCOMES = (
    "opt_out",
    "opted_out",
    "closed_politely",
    "closed",
    "resolved",
    "abusive_message",
    "not_ordered",
    "refuse",
    "refusal",
    "customer_refused",
    "refused_service",
    "refused",
    "rto_confirmed",
)
ADDRESS_MARKERS = re.compile(
    r"\b(?:address|flat|house|building|street|road|lane|colony|"
    r"apartment|landmark|pincode|pin\s*code)\b",
    re.IGNORECASE,
)


class ReminderProvider:
    async def send(
        self,
        conversation_id,
        awb,
        text,
        idempotency_key=None,
    ):
        raise NotImplementedError


class PendingProvider(ReminderProvider):
    async def send(
        self,
        conversation_id,
        awb,
        text,
        idempotency_key=None,
    ):
        return {"status": "not_configured", "error_category": "provider_unconfigured"}


class MockReminderProvider(ReminderProvider):
    def __init__(self):
        self.requests = {}

    async def send(
        self,
        conversation_id,
        awb,
        text,
        idempotency_key=None,
    ):
        if idempotency_key and idempotency_key in self.requests:
            return self.requests[idempotency_key]
        result = {
            "status": "queued",
            "provider_reference": f"MOCK-{conversation_id}",
        }
        if idempotency_key:
            self.requests[idempotency_key] = result
        return result


def reminder_provider_name():
    if REMINDER_PROVIDER == "mock" and ENVIRONMENT != "production":
        return "mock"
    if REMINDER_PROVIDER and REMINDER_PROVIDER_WEBHOOK_URL:
        return "webhook"
    return None


def get_reminder_provider():
    if REMINDER_PROVIDER == "mock" and ENVIRONMENT != "production":
        return MockReminderProvider()
    if REMINDER_PROVIDER and REMINDER_PROVIDER_WEBHOOK_URL:
        return WebhookReminderProvider(
            REMINDER_PROVIDER_WEBHOOK_URL,
        )
    return PendingProvider()


def _delivery_provider_name(provider):
    if isinstance(provider, PendingProvider):
        return None
    if isinstance(provider, WebhookReminderProvider):
        return "webhook"
    if isinstance(provider, MockReminderProvider):
        return "mock"
    return "custom"


def _retry_after_seconds(value, now=None):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            retry_at = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        current = time.time() if now is None else now
        return max(0.0, retry_at.timestamp() - current)


def _safe_failure_reason(reason):
    if not isinstance(reason, str):
        return "delivery issue"
    value = " ".join(mask_pii(reason).replace("\r", " ").replace("\n", " ").split())
    if (
        not value
        or "*" in value
        or ADDRESS_MARKERS.search(value)
        or re.search(r"\b\d{5,}\b", value)
    ):
        return "delivery issue"
    if re.search(r"[_-]", value) or value.isupper():
        value = re.sub(r"[_-]+", " ", value).lower().capitalize()
    return value[:80]


def build_reminder_text(language, awb, reason=None):
    brand = get_brand_config()
    configured_languages = brand.get(
        "supported_languages", ["en", "hi", "hinglish", "ta"]
    )
    if not isinstance(configured_languages, (list, tuple, set)):
        configured_languages = ["en", "hi", "hinglish", "ta"]
    language = language if language in configured_languages else "en"
    tone = str(brand.get("tone", "professional")).strip().lower()
    friendly = tone in {"friendly", "warm", "casual"}
    reason_text = _safe_failure_reason(reason)
    reason_key = reason_text.lower()
    reason_translations = {
        "customer not reachable": {
            "hi": "ग्राहक से संपर्क नहीं हो सका",
            "hinglish": "customer se sampark nahi ho saka",
            "ta": "வாடிக்கையாளரைத் தொடர்பு கொள்ள முடியவில்லை",
        },
        "recipient unavailable": {
            "hi": "प्राप्तकर्ता उपलब्ध नहीं थे",
            "hinglish": "recipient available nahi the",
            "ta": "பெறுநர் கிடைக்கவில்லை",
        },
        "delivery issue": {
            "hi": "डिलीवरी से जुड़ी समस्या",
            "hinglish": "delivery se judi problem",
            "ta": "டெலிவரி தொடர்பான சிக்கல்",
        },
    }
    reason_text = reason_translations.get(reason_key, {}).get(
        language, reason_text
    )
    shipment_suffix = str(awb or "")[-4:] or "shipment"
    templates = {
        "en": (
            "Hi, we're checking in about shipment ending {suffix}. "
            "The delivery attempt was unsuccessful ({reason}). "
            "If you still need help, please reply to this message."
            if friendly
            else
            "Hello, we're following up about shipment ending {suffix}. "
            "The delivery attempt was unsuccessful ({reason}). "
            "If you still need help, please reply to this message."
        ),
        "hi": (
            f"{'नमस्ते' if friendly else 'नमस्कार'}, "
            "हम शिपमेंट {suffix} की डिलीवरी के बारे में पूछ रहे हैं। "
            "प्रयास सफल नहीं हुआ ({reason})। अगर आपको मदद चाहिए, कृपया इसी "
            "संदेश का जवाब दें।"
        ),
        "hinglish": (
            f"{'Hi' if friendly else 'Namaste'}, shipment {shipment_suffix} ki delivery attempt successful nahi "
            "hui ({reason}). Agar aapko madad chahiye, kripya isi message ka "
            "reply dein."
        ),
        "ta": (
            f"{'வணக்கம்!' if friendly else 'வணக்கம்,'} "
            "{suffix} என்ற ஷிப்மென்ட்டின் டெலிவரி முயற்சி "
            "வெற்றியடையவில்லை ({reason}). உதவி தேவைப்பட்டால், இந்த "
            "செய்திக்குப் பதிலளிக்கவும்."
        ),
    }
    return templates.get(language, templates["en"]).format(
        suffix=shipment_suffix,
        reason=reason_text,
    )


class WebhookReminderProvider(ReminderProvider):
    def __init__(self, webhook_url):
        self.webhook_url = webhook_url

    async def send(
        self,
        conversation_id,
        awb,
        text,
        idempotency_key=None,
    ):
        import httpx
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                headers = {}
                if REMINDER_PROVIDER_API_KEY:
                    headers["Authorization"] = (
                        f"Bearer {REMINDER_PROVIDER_API_KEY}"
                    )
                if idempotency_key:
                    headers["Idempotency-Key"] = idempotency_key
                response = await client.post(
                    self.webhook_url,
                    headers=headers,
                    json={
                        "conversation_id": conversation_id,
                        "awb": awb,
                        "text": text,
                        "idempotency_key": idempotency_key,
                    },
                )
                if response.status_code == 429:
                    return {
                        "status": "rate_limited",
                        "error_category": "rate_limited",
                        "retry_after_seconds": _retry_after_seconds(
                            response.headers.get("Retry-After")
                        ),
                    }
                if response.status_code >= 500:
                    return {
                        "status": "uncertain",
                        "error_category": "provider_5xx",
                    }
                if response.status_code >= 400:
                    return {
                        "status": "failed",
                        "error_category": f"provider_http_{response.status_code}",
                    }
                try:
                    data = response.json() if response.content else {}
                except ValueError:
                    return {
                        "status": "uncertain",
                        "error_category": "provider_invalid_response",
                    }
                if not isinstance(data, dict):
                    return {
                        "status": "uncertain",
                        "error_category": "provider_invalid_response",
                    }
                provider_status = str(data.get("status", "")).lower()
                delivered = provider_status == "delivered" or data.get("delivered") is True
                if delivered:
                    provider_reference = (
                        data.get("provider_reference")
                        or data.get("id")
                        or data.get("reference")
                    )
                    return {
                        "status": "delivered",
                        "provider_reference": (
                            str(provider_reference)
                            if provider_reference is not None
                            else None
                        ),
                    }
                if provider_status == "sent":
                    return {
                        "status": "sent",
                        "provider_reference": _provider_reference(data),
                    }
                if provider_status in {"queued", "accepted", "pending"}:
                    return {
                        "status": "queued",
                        "provider_reference": _provider_reference(data),
                    }
                if provider_status in {"failed", "rejected"}:
                    return {
                        "status": "failed",
                        "error_category": "provider_rejected",
                    }
                return {
                    "status": "uncertain",
                    "error_category": "provider_not_confirmed",
                }
        except httpx.TimeoutException:
            return {"status": "uncertain", "error_category": "provider_timeout"}
        except httpx.RequestError:
            return {
                "status": "uncertain",
                "error_category": "provider_network_outcome_unknown",
            }


def _provider_reference(data):
    value = (
        data.get("provider_reference")
        or data.get("id")
        or data.get("reference")
    )
    return str(value) if value is not None else None


def _insert_timeline_event(c, awb, name, detail, now):
    created_at = datetime.fromtimestamp(now, timezone.utc).isoformat()
    c.execute(
        """
        INSERT INTO timeline (awb, event, detail, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (awb, name, detail, created_at)
    )


def _idempotency_key(conversation_id):
    digest = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()
    return "reminder:" + digest


def _eligible_outcome(outcome):
    return (outcome or "").lower() not in TERMINAL_OUTCOMES


def queue_safe_reminder_retry(c, conversation_id, now=None):
    provider_name = reminder_provider_name()
    if not REMINDER_PROVIDER_IDEMPOTENT or not provider_name:
        return "idempotency_not_configured"
    row = c.execute(
        """
        SELECT d.status, d.attempts, d.idempotency_key, d.provider_accepted,
               cv.awb, cv.status AS conversation_status, cv.outcome, r.state,
               EXISTS (
                   SELECT 1 FROM messages m
                   WHERE m.conversation_id=cv.id AND m.role='customer'
               ) AS customer_replied
        FROM reminder_deliveries d
        JOIN conversations cv ON cv.id=d.conversation_id
        JOIN conversation_reminders r ON r.conversation_id=d.conversation_id
        WHERE d.conversation_id=?
        """,
        (conversation_id,),
    ).fetchone()
    if not row:
        return "not_found"
    if (
        row["status"] != "uncertain"
        or row["provider_accepted"]
        or row["attempts"] >= REMINDER_MAX_ATTEMPTS
        or row["conversation_status"] != "open"
        or not _eligible_outcome(row["outcome"])
        or row["state"] != "waiting_reply"
        or row["customer_replied"]
    ):
        return "not_retryable"

    current_time = time.time() if now is None else now
    current_iso = datetime.fromtimestamp(current_time, timezone.utc).isoformat()
    changed = c.execute(
        """
        UPDATE reminder_deliveries
        SET status='pending', provider=?, idempotency_key=COALESCE(?, idempotency_key),
            next_attempt_at=?, error_category='operator_safe_retry',
            updated_at=?
        WHERE conversation_id=? AND status='uncertain'
          AND provider_accepted=0 AND attempts < ?
        """,
        (
            provider_name,
            row["idempotency_key"] or _idempotency_key(conversation_id),
            current_time,
            current_iso,
            conversation_id,
            REMINDER_MAX_ATTEMPTS,
        ),
    ).rowcount
    if not changed:
        return "not_retryable"
    _insert_timeline_event(
        c,
        row["awb"],
        "REMINDER_RETRY_QUEUED",
        "Operator queued a retry using confirmed provider-side idempotency.",
        current_time,
    )
    return "queued"


def create_initial_reminder(c, conversation_id, now=None, reason=None):
    current_time = time.time() if now is None else now
    safe_reason = _safe_failure_reason(reason)
    c.execute(
        """
        INSERT OR IGNORE INTO conversation_reminders
        (conversation_id, state, due_at, reminded_at, handed_off_at, reason)
        VALUES (?, 'waiting_reminder', ?, NULL, NULL, ?)
        """,
        (conversation_id, current_time + REMINDER_TIMEOUT_SECONDS, safe_reason)
    )


def initialize_reminders(now=None):
    current_time = time.time() if now is None else now
    current_iso = datetime.fromtimestamp(current_time, timezone.utc).isoformat()
    provider_configured = reminder_provider_name() is not None
    can_retry_safely = REMINDER_PROVIDER_IDEMPOTENT and provider_configured
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            """
            INSERT OR IGNORE INTO conversation_reminders
            (conversation_id, state, due_at, reminded_at, handed_off_at)
            SELECT cv.id, 'waiting_reminder', ?, NULL, NULL
            FROM conversations cv
            WHERE cv.status='open'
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
            """,
            (current_time + REMINDER_TIMEOUT_SECONDS,)
        )
        sending_rows = c.execute(
            """
            SELECT conversation_id, attempts
            FROM reminder_deliveries
            WHERE status='sending'
            """
        ).fetchall()
        for row in sending_rows:
            if can_retry_safely and row["attempts"] < REMINDER_MAX_ATTEMPTS:
                c.execute(
                    """
                    UPDATE reminder_deliveries
                    SET status='pending', idempotency_key=COALESCE(
                            idempotency_key, ?),
                        next_attempt_at=?, error_category=NULL, updated_at=?
                    WHERE conversation_id=? AND status='sending'
                    """,
                    (
                        _idempotency_key(row["conversation_id"]),
                        current_time,
                        current_iso,
                        row["conversation_id"],
                    ),
                )
            else:
                c.execute(
                    """
                    UPDATE reminder_deliveries
                    SET status='uncertain',
                        error_category='process_restart_before_confirmation',
                        updated_at=?
                    WHERE conversation_id=? AND status='sending'
                    """,
                    (current_iso, row["conversation_id"]),
                )
        if can_retry_safely:
            c.execute(
                """
                UPDATE reminder_deliveries
                SET status='pending', next_attempt_at=?,
                    error_category='safe_idempotent_recovery', updated_at=?
                WHERE status='uncertain' AND attempts < ?
                """,
                (current_time, current_iso, REMINDER_MAX_ATTEMPTS),
            )
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def cancel_automated_reminder(
    c,
    conversation_id,
    reason="conversation_state_changed",
    now=None,
):
    current_time = time.time() if now is None else now
    reminder = c.execute(
        """
        SELECT state FROM conversation_reminders
        WHERE conversation_id=?
        """,
        (conversation_id,),
    ).fetchone()
    if not reminder or reminder["state"] not in ACTIVE_STATES:
        return False

    new_state = "replied" if reason == "customer_reply" else "cancelled"
    changed = c.execute(
        """
        UPDATE conversation_reminders
        SET state=?, due_at=NULL
        WHERE conversation_id=? AND state IN ('waiting_reminder', 'waiting_reply')
        """,
        (new_state, conversation_id),
    ).rowcount
    if not changed:
        return False

    c.execute(
        """
        UPDATE reminder_deliveries
        SET status='cancelled', next_attempt_at=NULL,
            error_category=?, updated_at=?
        WHERE conversation_id=?
          AND (
              status IN ('pending', 'not_configured')
              OR (status='queued' AND provider_accepted=0)
          )
        """,
        (
            reason,
            datetime.fromtimestamp(current_time, timezone.utc).isoformat(),
            conversation_id,
        ),
    )
    conversation = c.execute(
        "SELECT awb FROM conversations WHERE id=?",
        (conversation_id,),
    ).fetchone()
    if conversation:
        _insert_timeline_event(
            c,
            conversation["awb"],
            "REMINDER_CANCELLED",
            "Pending reminder stopped: " + reason.replace("_", " "),
            current_time,
        )
    return True


def record_customer_activity(conversation_id, now=None):
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        conversation = c.execute(
            "SELECT status FROM conversations WHERE id=?",
            (conversation_id,)
        ).fetchone()
        if not conversation or conversation["status"] != "open":
            c.rollback()
            return False

        cancel_automated_reminder(
            c,
            conversation_id,
            reason="customer_reply",
            now=now,
        )
        c.commit()
        return True
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()



def process_due_reminders(now=None):
    current_time = time.time() if now is None else now
    current_iso = datetime.fromtimestamp(
        current_time, timezone.utc
    ).isoformat()
    c = db()
    counts = {"reminders_prepared": 0, "handed_off": 0}

    try:
        c.execute("BEGIN IMMEDIATE")
        due_rows = c.execute(
            """
            SELECT r.conversation_id, r.state, r.reason, cv.awb,
                   cv.status, cv.language, cv.outcome,
                   EXISTS (
                       SELECT 1 FROM messages m
                       WHERE m.conversation_id=cv.id
                         AND m.role='customer'
                   ) AS customer_replied
            FROM conversation_reminders r
            JOIN conversations cv ON cv.id=r.conversation_id
            WHERE r.state IN ('waiting_reminder', 'waiting_reply')
              AND r.due_at IS NOT NULL
              AND r.due_at <= ?
            ORDER BY r.due_at, r.conversation_id
            LIMIT ?
            """,
            (current_time, REMINDER_BATCH_SIZE),
        ).fetchall()

        for row in due_rows:
            conversation_id = row["conversation_id"]

            if (
                row["status"] != "open"
                or not _eligible_outcome(row["outcome"])
                or row["customer_replied"]
            ):
                cancel_automated_reminder(
                    c,
                    conversation_id,
                    reason=(
                        "customer_reply"
                        if row["customer_replied"]
                        else "conversation_not_eligible"
                    ),
                    now=current_time,
                )
                continue

            if row["state"] == "waiting_reminder":
                provider_name = reminder_provider_name()
                reminder_text = build_reminder_text(
                    row["language"],
                    row["awb"],
                    row["reason"],
                )

                if not provider_name:
                    inserted = c.execute(
                        """
                        INSERT OR IGNORE INTO reminder_deliveries
                        (conversation_id, provider, status, attempts,
                         idempotency_key, error_category, created_at,
                         updated_at, next_attempt_at, message_text)
                        VALUES (?, 'not_configured', 'not_configured',
                                0, ?, 'provider_unconfigured',
                                ?, ?, NULL, ?)
                        """,
                        (
                            conversation_id,
                            _idempotency_key(conversation_id),
                            current_iso,
                            current_iso,
                            reminder_text,
                        ),
                    ).rowcount

                    # Keep waiting_reminder. No customer reply timer.
                    c.execute(
                        """
                        UPDATE conversation_reminders
                        SET due_at=?, reminded_at=NULL
                        WHERE conversation_id=?
                          AND state='waiting_reminder'
                        """,
                        (
                            current_time
                            + REMINDER_RATE_LIMIT_RETRY_SECONDS,
                            conversation_id,
                        ),
                    )

                    if inserted:
                        _insert_timeline_event(
                            c,
                            row["awb"],
                            "REMINDER_PREPARED",
                            "Reminder deferred: messaging provider is not "
                            "configured. No message was sent.",
                            current_time,
                        )
                    continue

                # Create or retain the delivery record.
                c.execute(
                    """
                    INSERT OR IGNORE INTO reminder_deliveries
                    (conversation_id, provider, status, attempts,
                     idempotency_key, error_category, created_at,
                     updated_at, next_attempt_at, message_text)
                    VALUES (?, ?, 'queued', 0, ?, NULL,
                            ?, ?, NULL, ?)
                    """,
                    (
                        conversation_id,
                        provider_name,
                        _idempotency_key(conversation_id),
                        current_iso,
                        current_iso,
                        reminder_text,
                    ),
                )

                changed = c.execute(
                    """
                    UPDATE conversation_reminders
                    SET state='waiting_reply',
                        due_at=NULL,
                        reminded_at=NULL
                    WHERE conversation_id=?
                      AND state='waiting_reminder'
                      AND due_at <= ?
                    """,
                    (conversation_id, current_time),
                ).rowcount

                if changed:
                    _insert_timeline_event(
                        c,
                        row["awb"],
                        "REMINDER_PREPARED",
                        "Reminder prepared; waiting for provider confirmation.",
                        current_time,
                    )
                    counts["reminders_prepared"] += 1

            elif row["state"] == "waiting_reply":
                delivery = c.execute(
                    """
                    SELECT status, provider_accepted
                    FROM reminder_deliveries
                    WHERE conversation_id=?
                    """,
                    (conversation_id,),
                ).fetchone()

                # Never treat an unconfigured or unaccepted message
                # as a customer notification.
                if (
                    not delivery
                    or not delivery["provider_accepted"]
                    or delivery["status"] not in (
                        "queued", "sent", "delivered"
                    )
                ):
                    if delivery and delivery["status"] == "not_configured":
                        c.execute(
                            """
                            UPDATE conversation_reminders
                            SET state='waiting_reminder',
                                due_at=?,
                                reminded_at=NULL
                            WHERE conversation_id=?
                              AND state='waiting_reply'
                            """,
                            (
                                current_time
                                + REMINDER_RATE_LIMIT_RETRY_SECONDS,
                                conversation_id,
                            ),
                        )
                    else:
                        c.execute(
                            """
                            UPDATE conversation_reminders
                            SET due_at=NULL, reminded_at=NULL
                            WHERE conversation_id=?
                              AND state='waiting_reply'
                            """,
                            (conversation_id,),
                        )
                    continue

                changed = c.execute(
                    """
                    UPDATE conversations
                    SET status='needs_human'
                    WHERE id=? AND status='open'
                    """,
                    (conversation_id,),
                ).rowcount

                if changed:
                    delivery_status = delivery["status"]

                    c.execute(
                        """
                        UPDATE reminder_deliveries
                        SET status='cancelled',
                            next_attempt_at=NULL,
                            error_category='no_reply_handoff',
                            updated_at=?
                        WHERE conversation_id=?
                          AND status IN ('pending', 'not_configured')
                        """,
                        (current_iso, conversation_id),
                    )

                    if delivery_status == "delivered":
                        detail = (
                            "Customer did not reply after provider-confirmed "
                            "reminder delivery; conversation moved to ops review."
                        )
                    elif delivery_status == "sent":
                        detail = (
                            "Customer did not reply after provider-confirmed "
                            "send; conversation moved to ops review."
                        )
                    else:
                        detail = (
                            "Customer did not reply after provider accepted "
                            "the reminder into its queue; conversation moved "
                            "to ops review."
                        )

                    c.execute(
                        """
                        UPDATE conversation_reminders
                        SET state='handed_off',
                            due_at=NULL,
                            handed_off_at=?
                        WHERE conversation_id=?
                          AND state='waiting_reply'
                        """,
                        (current_time, conversation_id),
                    )

                    _insert_timeline_event(
                        c,
                        row["awb"],
                        "REMINDER_HANDOFF",
                        detail,
                        current_time,
                    )
                    counts["handed_off"] += 1

        c.execute(
            """
            UPDATE reminder_scheduler_state
            SET last_run_at=?, last_error=NULL
            WHERE id=1
            """,
            (current_iso,),
        )
        c.commit()
        return counts

    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def _claim_pending_reminders(now=None, limit=None, provider_name=None):
    current_time = time.time() if now is None else now
    current_iso = datetime.fromtimestamp(current_time, timezone.utc).isoformat()
    provider_name = provider_name or reminder_provider_name()
    if not provider_name:
        return []

    safe_uncertain_retry = REMINDER_PROVIDER_IDEMPOTENT
    statuses = ["queued", "pending", "not_configured"]
    if safe_uncertain_retry:
        statuses.append("uncertain")
    status_placeholders = ",".join("?" for _ in statuses)
    batch_limit = min(
        REMINDER_BATCH_SIZE,
        REMINDER_BATCH_SIZE if limit is None else max(1, limit),
    )
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            """
            UPDATE reminder_deliveries
            SET status='failed', error_category='retry_limit_exhausted',
                next_attempt_at=NULL, updated_at=?
            WHERE status='pending' AND attempts >= ?
            """,
            (current_iso, REMINDER_MAX_ATTEMPTS),
        )
        rows = c.execute(
            f"""
            SELECT d.conversation_id, d.status, d.attempts, d.idempotency_key,
                   d.message_text, cv.awb, cv.language, cv.outcome, r.reason
            FROM reminder_deliveries d
            JOIN conversations cv ON cv.id=d.conversation_id
            JOIN conversation_reminders r ON r.conversation_id=d.conversation_id
            WHERE d.status IN ({status_placeholders})
              AND d.provider_accepted=0
              AND d.attempts < ?
              AND (d.next_attempt_at IS NULL OR d.next_attempt_at <= ?)
              AND cv.status='open'
              AND COALESCE(cv.outcome, '') NOT IN (
                    'opt_out', 'closed_politely', 'abusive_message',
                    'not_ordered', 'refused', 'rto_confirmed', 'opted_out',
                    'closed', 'resolved', 'refuse', 'refusal',
                    'customer_refused', 'refused_service'
              )
              AND r.state='waiting_reply'
              AND NOT EXISTS (
                    SELECT 1 FROM messages m
                    WHERE m.conversation_id=cv.id AND m.role='customer'
              )
            ORDER BY d.created_at, d.conversation_id
            LIMIT ?
            """,
            (*statuses, REMINDER_MAX_ATTEMPTS, current_time, batch_limit),
        ).fetchall()

        claimed = []
        for row in rows:
            conversation_id = row["conversation_id"]
            key = row["idempotency_key"] or _idempotency_key(conversation_id)
            text = row["message_text"] or build_reminder_text(
                row["language"], row["awb"], row["reason"]
            )
            result = c.execute(
                """
                UPDATE reminder_deliveries
                SET status='sending', provider=?, provider_reference=NULL,
                    provider_accepted=0, idempotency_key=?, message_text=?,
                    next_attempt_at=NULL,
                    updated_at=?
                WHERE conversation_id=? AND status=?
                """,
                (
                    provider_name,
                    key,
                    text,
                    current_iso,
                    conversation_id,
                    row["status"],
                ),
            )
            if result.rowcount:
                claimed.append(
                    (conversation_id, row["awb"], key, text, row["attempts"])
                )
        c.commit()
        return claimed
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def _eligible_for_delivery(c, conversation_id):
    row = c.execute(
        """
        SELECT cv.status, cv.outcome, r.state,
               EXISTS (
                   SELECT 1 FROM messages m
                   WHERE m.conversation_id=cv.id AND m.role='customer'
               ) AS customer_replied
        FROM conversations cv
        JOIN conversation_reminders r ON r.conversation_id=cv.id
        WHERE cv.id=?
        """,
        (conversation_id,),
    ).fetchone()
    return bool(
        row
        and row["status"] == "open"
        and _eligible_outcome(row["outcome"])
        and row["state"] == "waiting_reply"
        and not row["customer_replied"]
    )


def _prepare_claim_for_send(conversation_id):
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        if _eligible_for_delivery(c, conversation_id):
            c.commit()
            return True
        cancel_automated_reminder(
            c,
            conversation_id,
            reason="conversation_not_eligible",
        )
        c.execute(
            """
            UPDATE reminder_deliveries
            SET status='cancelled', next_attempt_at=NULL,
                error_category='conversation_not_eligible',
                updated_at=?
            WHERE conversation_id=? AND status='sending'
            """,
            (datetime.now(timezone.utc).isoformat(), conversation_id),
        )
        c.commit()
        return False
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def _set_scheduler_error(error_type):
    c = db()
    try:
        c.execute(
            """
            UPDATE reminder_scheduler_state
            SET last_run_at=?, last_error=?
            WHERE id=1
            """,
            (datetime.now(timezone.utc).isoformat(), error_type),
        )
        c.commit()
    finally:
        c.close()


def _finish_delivery(conversation_id, awb, result, previous_attempts):
    current_time = time.time()
    current_iso = datetime.fromtimestamp(current_time, timezone.utc).isoformat()
    status = str(result.get("status", "uncertain")).lower()
    allowed_statuses = {
        "delivered", "sent", "queued", "failed", "uncertain",
        "rate_limited", "not_configured",
    }
    if status == "timeout":
        status = "uncertain"
    if status not in allowed_statuses:
        status = "uncertain"
    raw_category = result.get("error_category")
    category = None
    if raw_category is not None:
        category = (
            raw_category
            if isinstance(raw_category, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw_category)
            else "provider_error"
        )
    provider_reference = result.get("provider_reference")
    provider_reference = (
        str(provider_reference) if provider_reference is not None else None
    )
    next_attempt_at = None
    attempts = previous_attempts + (status != "not_configured")

    if status == "rate_limited":
        retry_after = result.get("retry_after_seconds")
        if not isinstance(retry_after, (int, float)) or retry_after < 0:
            retry_after = REMINDER_RATE_LIMIT_RETRY_SECONDS
        if attempts < REMINDER_MAX_ATTEMPTS:
            status = "pending"
            next_attempt_at = current_time + retry_after
        else:
            status = "failed"
            category = "retry_limit_exhausted"
    elif status == "uncertain" and REMINDER_PROVIDER_IDEMPOTENT:
        if attempts < REMINDER_MAX_ATTEMPTS:
            status = "pending"
            next_attempt_at = current_time + REMINDER_RATE_LIMIT_RETRY_SECONDS

    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        current = c.execute(
            """
            SELECT cv.status, cv.outcome, r.state,
                   EXISTS (
                       SELECT 1 FROM messages m
                       WHERE m.conversation_id=cv.id AND m.role='customer'
                   ) AS customer_replied
            FROM conversations cv
            JOIN conversation_reminders r ON r.conversation_id=cv.id
            WHERE cv.id=?
            """,
            (conversation_id,),
        ).fetchone()
        still_eligible = bool(
            current
            and current["status"] == "open"
            and _eligible_outcome(current["outcome"])
            and current["state"] == "waiting_reply"
            and not current["customer_replied"]
        )
        # A provider's confirmed result is factual even if the conversation
        # changed while the external request was in flight.
        if not still_eligible and status in {"pending", "not_configured"}:
            status = "cancelled"
            next_attempt_at = None
            category = "conversation_not_eligible"

        delivered_at = current_iso if status == "delivered" else None
        c.execute(
            """
            UPDATE reminder_deliveries
            SET status=?, attempts=?, provider_reference=?,
                provider_accepted=?, error_category=?,
                delivered_at=COALESCE(?, delivered_at),
                next_attempt_at=?, updated_at=?
            WHERE conversation_id=? AND status='sending'
            """,
            (
                status,
                attempts,
                provider_reference
                if status in {"delivered", "sent", "queued"}
                else None,
                1 if status in {"delivered", "sent", "queued"} else 0,
                category,
                delivered_at,
                next_attempt_at,
                current_iso,
                conversation_id,
            ),
        )

        if still_eligible and status in {"delivered", "sent", "queued"}:
            c.execute(
                """
                UPDATE conversation_reminders
                SET due_at=?, reminded_at=?
                WHERE conversation_id=? AND state='waiting_reply'
                """,
                (
                    current_time + REMINDER_TIMEOUT_SECONDS,
                    current_time,
                    conversation_id,
                ),
            )

        event_names = {
            "delivered": "REMINDER_DELIVERED",
            "sent": "REMINDER_SENT",
            "queued": "REMINDER_QUEUED",
            "failed": "REMINDER_FAILED",
            "uncertain": "REMINDER_UNCERTAIN",
        }
        event_name = event_names.get(status)
        if event_name:
            detail = {
                "delivered": "Messaging provider confirmed reminder delivery.",
                "sent": "Messaging provider confirmed reminder sent; delivery is not confirmed.",
                "queued": "Messaging provider accepted reminder into its queue; delivery is not confirmed.",
                "failed": "Reminder provider reported a definite failure: "
                + str(category or "provider_failure"),
                "uncertain": "Reminder delivery outcome is uncertain: "
                + str(category or "provider_outcome_unknown"),
            }[status]
            _insert_timeline_event(c, awb, event_name, detail, current_time)

        c.commit()
    except sqlite3.Error:
        c.rollback()
        c.close()
        _persist_uncertain_delivery(conversation_id, current_iso)
        raise
    finally:
        if c:
            c.close()


def _persist_uncertain_delivery(conversation_id, current_iso=None):
    current_iso = current_iso or datetime.now(timezone.utc).isoformat()
    c = db()
    try:
        c.execute(
            """
            UPDATE reminder_deliveries
            SET status='uncertain', provider_reference=NULL,
                next_attempt_at=NULL,
                error_category='provider_response_lost', updated_at=?
            WHERE conversation_id=? AND status='sending'
            """,
            (current_iso, conversation_id),
        )
        c.commit()
    finally:
        c.close()


async def deliver_pending_reminders():
    provider = get_reminder_provider()
    if isinstance(provider, PendingProvider):
        await asyncio.to_thread(_mark_provider_unconfigured)
        return 0
    processed = 0
    for _ in range(REMINDER_BATCH_SIZE):
        claimed = await asyncio.to_thread(
            _claim_pending_reminders,
            limit=1,
            provider_name=_delivery_provider_name(provider),
        )
        if not claimed:
            break
        conversation_id, awb, key, text, attempts = claimed[0]
        if not await asyncio.to_thread(_prepare_claim_for_send, conversation_id):
            processed += 1
            continue
        try:
            result = await provider.send(
                conversation_id,
                awb,
                text,
                idempotency_key=key,
            )
            if not isinstance(result, dict):
                result = {
                    "status": "uncertain",
                    "error_category": "invalid_provider_result",
                }
        except Exception as exc:
            logging.error(
                "Reminder provider call failed; outcome marked uncertain: "
                "error_type=%s",
                type(exc).__name__,
            )
            result = {
                "status": "uncertain",
                "error_category": "provider_exception",
            }
        await asyncio.to_thread(
            _finish_delivery,
            conversation_id,
            awb,
            result,
            attempts,
        )
        processed += 1
    return processed


def _mark_provider_unconfigured():
    c = db()
    try:
        c.execute(
            """
            UPDATE reminder_deliveries
            SET status='not_configured', provider='not_configured',
                error_category='provider_unconfigured',
                next_attempt_at=NULL, updated_at=?
            WHERE status IN ('pending', 'queued')
              AND provider_accepted=0
            """,
            (datetime.now(timezone.utc).isoformat(),),
        )
        c.commit()
    finally:
        c.close()


async def reminder_worker():
    while True:
        try:
            await asyncio.to_thread(process_due_reminders)
            await deliver_pending_reminders()
        except Exception as exc:
            logging.exception(
                "Reminder scheduler cycle failed: error_type=%s error=%s",
                type(exc).__name__,
                str(exc)[:300],
            )
            try:
                await asyncio.to_thread(_set_scheduler_error, type(exc).__name__)
            except sqlite3.Error:
                logging.error("Reminder scheduler error state could not be saved")
        await asyncio.sleep(REMINDER_POLL_INTERVAL_SECONDS)


@asynccontextmanager
async def reminder_lifespan(_app):
    initialize_reminders()
    worker = asyncio.create_task(reminder_worker())
    try:
        yield
    finally:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
