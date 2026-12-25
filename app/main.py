import hashlib
import hmac
import json
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from starlette.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .config import (
    EVAL_ENABLED,
    OPERATOR_AUTH_ENABLED,
    ENVIRONMENT,
    CORS_ALLOWED_ORIGINS,
    TMS_API_KEY,
    get_brand_config,
    WEBHOOK_SECRET,
    WEBHOOK_SIGNATURE_HEADER,
    WEBHOOK_TIMESTAMP_HEADER,
    WEBHOOK_EVENT_ID_HEADER,
    WEBHOOK_REPLAY_WINDOW_SECONDS,
    CHAT_VERIFICATION_MODE,
    CHAT_VERIFICATION_SECRET,
    CHAT_TOKEN_SECRET,
    CHAT_TOKEN_TTL_SECONDS,
    WHATSAPP_APP_SECRET,
    WHATSAPP_WEBHOOK_VERIFY_TOKEN,
)
from .tms import TMSClient
from .whatsapp import (
    send_text_message,
    WHATSAPP_PHONE_NUMBER_ID,
)
from .store import (
    db, event, add_message, get_conversation,
    save_whatsapp_contact,
    find_whatsapp_contact,
    find_active_whatsapp_contact,
    claim_whatsapp_inbound,
    update_whatsapp_inbound_event,
    get_whatsapp_inbound_event,
    save_whatsapp_reply,
    claim_whatsapp_send,
    finish_whatsapp_send,
)
from .agent import (
    detect_language,
    classify,
    is_explicit_rto_confirmation,
    reply,
)
from .security import (
    mask_pii, encrypt_address, decrypt_address,
    encrypt_secret, decrypt_secret, whatsapp_phone_hash,
)
from .reminders import (
    cancel_automated_reminder,
    create_initial_reminder,
    record_customer_activity,
    reminder_lifespan,
)
from .auth import (
    create_chat_token,
    login,
    require_operator,
    verify_chat_token,
)

app = FastAPI(
    title="Dellivery NDR Rescue",
    lifespan=reminder_lifespan,
    docs_url=None if ENVIRONMENT == "production" or OPERATOR_AUTH_ENABLED else "/docs",
    redoc_url=None if ENVIRONMENT == "production" or OPERATOR_AUTH_ENABLED else "/redoc",
)
if CORS_ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Cache-Control"] = "no-store"
    return response
from .dashboard import (
    router as dashboard_router,
    safe_conversation_message,
    safe_conversation_outcome,
)
app.include_router(dashboard_router)
IST = ZoneInfo("Asia/Kolkata")
AI_PROCESSING_LEASE_SECONDS = 300
CONVERSATION_STATUSES = {
    "open",
    "needs_human",
    "resolved",
    "closed",
    "opted_out",
}
ALLOWED_STATUS_TRANSITIONS = {
    "open": {"needs_human", "resolved", "closed", "opted_out"},
    "needs_human": {"open"},
    "resolved": set(),
    "closed": set(),
    "opted_out": set(),
}


class Start(BaseModel):
    awb: str
    tms_api_key: str


class Incoming(BaseModel):
    text: str


class OperatorLogin(BaseModel):
    username: str
    password: str


class ChatStart(BaseModel):
    awb: str


class ChatSessionRequest(BaseModel):
    awb: str
    verification_code: str | None = None


def client(key):
    return TMSClient(key)


def make_key(cid, action, payload):
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(f"{cid}:{action}:{raw}".encode()).hexdigest()


def parse_delivery_request(text):
    t = str(text or "").lower().strip()
    today = datetime.now(IST).date()
    chosen_date = None

    if "day after tomorrow" in t or "parso" in t or "\u092a\u0930\u0938\u094b\u0902" in t or "\u0ba8\u0bbe\u0bb3\u0bc8 \u0bae\u0bb1\u0bc1\u0ba8\u0bbe\u0bb3\u0bcd" in t:
        chosen_date = today + timedelta(days=2)
    elif "tomorrow" in t or "next day" in t or "kal" in t or "\u0915\u0932" in t or "\u0ba8\u0bbe\u0bb3\u0bc8" in t:
        chosen_date = today + timedelta(days=1)
    elif "today" in t or "aaj" in t or "\u0906\u091c" in t or "\u0b87\u0ba9\u0bcd\u0bb1\u0bc1" in t:
        chosen_date = today

    months = {
        "january": 1, "february": 2, "march": 3, "april": 4,
        "may": 5, "june": 6, "july": 7, "august": 8,
        "september": 9, "october": 10, "november": 11, "december": 12
    }

    if chosen_date is None:
        m = re.search(r"\b(\d{1,2})\s+([a-z]+)\s+(\d{4})\b", t)
        if m and m.group(2) in months:
            try:
                chosen_date = date(int(m.group(3)), months[m.group(2)], int(m.group(1)))
            except ValueError:
                return None, None, "invalid"

    if chosen_date is None:
        m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", t)
        if m:
            try:
                chosen_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                return None, None, "invalid"

    if chosen_date is None:
        m = re.search(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", t)
        if m:
            try:
                chosen_date = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                return None, None, "invalid"

    if chosen_date is None:
        return None, None, "missing_date"

    if any(x in t for x in ("morning", "subah", "\u0938\u0941\u092c\u0939", "\u0b95\u0bbe\u0bb2\u0bc8")):
        slot = "morning"
    elif any(x in t for x in ("afternoon", "dopahar", "\u0926\u094b\u092a\u0939\u0930", "\u0bae\u0ba4\u0bbf\u0baf\u0bae\u0bcd")):
        slot = "afternoon"
    elif any(x in t for x in ("evening", "shaam", "\u0936\u093e\u092e", "\u0bae\u0bbe\u0bb2\u0bc8")):
        slot = "evening"
    else:
        return chosen_date, None, "missing_slot"

    if chosen_date < today or chosen_date > today + timedelta(days=3):
        return chosen_date, slot, "out_of_range"
    if chosen_date.weekday() == 6:
        return chosen_date, slot, "sunday"
    return chosen_date, slot, "valid"


def save_pending(cid, pending):
    c = db()
    try:
        stored = pending
        if pending and pending.get("action") in {
            "address_collect",
            "address_confirm"
        }:
            stored = dict(pending)
            stored["payload"] = encrypt_address(
                json.dumps(pending.get("payload") or {}, ensure_ascii=False)
            )
            stored["_encrypted"] = True

        c.execute(
            "UPDATE conversations SET outcome=? WHERE id=?",
            (json.dumps(stored, ensure_ascii=False) if stored else None, cid)
        )
        c.commit()
    finally:
        c.close()


def read_pending(cid):
    c = db()
    try:
        row = c.execute(
            "SELECT outcome FROM conversations WHERE id=?", (cid,)
        ).fetchone()
        if not row or not row["outcome"]:
            return None

        try:
            value = json.loads(row["outcome"])
            if not isinstance(value, dict):
                return None

            if (
                value.get("action") in {"address_collect", "address_confirm"}
                and value.get("_encrypted")
            ):
                value["payload"] = json.loads(decrypt_address(value["payload"]))
                value.pop("_encrypted", None)

            return value
        except (ValueError, TypeError):
            return None
    finally:
        c.close()


async def perform_write(t, cid, awb, action, payload, claim=False):
    key = make_key(cid, action, payload)
    c = db()
    now = datetime.now(IST).isoformat()
    try:
        c.execute("BEGIN IMMEDIATE")
        old = c.execute(
            "SELECT result FROM writes WHERE idempotency_key=?",
            (key,),
        ).fetchone()
        if old:
            c.rollback()
            if old["result"] is None:
                raise HTTPException(409, "This write needs reconciliation")
            return json.loads(old["result"])

        reconciliation = c.execute(
            "SELECT status FROM write_reconciliation WHERE idempotency_key=?",
            (key,),
        ).fetchone()
        if reconciliation:
            status = reconciliation["status"]
            c.rollback()
            if status in {"pending", "uncertain"}:
                raise HTTPException(
                    409,
                    "This write is pending or uncertain; manual reconciliation is required",
                )
            if status == "failed":
                raise HTTPException(409, "This write previously failed")

        if claim:
            claimed = c.execute(
                "SELECT idempotency_key FROM rto_write_claims "
                "WHERE idempotency_key=?",
                (key,)
            ).fetchone()
            if claimed:
                raise HTTPException(
                    409,
                    "This RTO request is already being processed or needs review"
                )

            c.execute(
                """INSERT INTO rto_write_claims
                   (idempotency_key, conversation_id, created_at)
                   VALUES (?, ?, ?)""",
                (key, cid, datetime.now(IST).isoformat())
            )
        c.execute(
            """
            INSERT INTO write_reconciliation
            (idempotency_key, awb, action, status, error_category,
             created_at, updated_at)
            VALUES (?, ?, ?, 'pending', NULL, ?, ?)
            """,
            (key, awb, action, now, now),
        )
        c.commit()
    except HTTPException:
        if c.in_transaction:
            c.rollback()
        raise
    finally:
        c.close()

    try:
        result = await t.write(awb, action, payload, key)
    except Exception as exc:
        status = "uncertain"
        error_category = "network_or_timeout"
        if getattr(getattr(exc, "response", None), "status_code", None):
            status_code = exc.response.status_code
            if status_code < 500:
                status = "failed"
                error_category = f"http_{status_code}"
        c = db()
        try:
            c.execute("BEGIN IMMEDIATE")
            c.execute(
                """
                UPDATE write_reconciliation
                SET status=?, error_category=?, updated_at=?
                WHERE idempotency_key=? AND status='pending'
                """,
                (status, error_category, datetime.now(IST).isoformat(), key),
            )
            c.commit()
        finally:
            c.close()
        raise

    # Redact address and contact details from every stored TMS response.
    def sanitize_result(value):
        sensitive_keys = {
            "address", "line1", "line2", "city",
            "pincode", "postal_code", "postcode",
            "phone", "mobile", "email"
        }

        if isinstance(value, dict):
            cleaned = {}
            for field, item in value.items():
                if str(field).lower() in sensitive_keys:
                    cleaned[field] = "[REDACTED]"
                else:
                    cleaned[field] = sanitize_result(item)
            return cleaned

        if isinstance(value, list):
            return [sanitize_result(item) for item in value]

        return value

    stored_result = sanitize_result(result)

    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            """INSERT OR IGNORE INTO writes
               (idempotency_key, awb, action, result)
               VALUES (?, ?, ?, ?)""",
            (key, awb, action, json.dumps(stored_result, default=str))
        )
        c.execute(
            """
            UPDATE write_reconciliation
            SET status='confirmed', error_category=NULL, updated_at=?
            WHERE idempotency_key=? AND status='pending'
            """,
            (datetime.now(IST).isoformat(), key),
        )
        if claim:
            c.execute(
                "DELETE FROM rto_write_claims WHERE idempotency_key=?",
                (key,)
            )
        c.commit()
    finally:
        c.close()
    return result


def update_conversation(cid, status=None, outcome=None):
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT status FROM conversations WHERE id=?",
            (cid,),
        ).fetchone()
        if not row:
            c.rollback()
            return

        if status is not None:
            current_status = row["status"]
            if status not in CONVERSATION_STATUSES:
                raise ValueError(f"Unsupported conversation status: {status}")
            if (
                status != current_status
                and status not in ALLOWED_STATUS_TRANSITIONS.get(
                    current_status, set()
                )
            ):
                raise ValueError(
                    f"Invalid conversation status transition: "
                    f"{current_status} -> {status}"
                )
            if outcome is not None:
                c.execute(
                    "UPDATE conversations SET status=?, outcome=? WHERE id=?",
                    (status, outcome, cid),
                )
            else:
                c.execute(
                    "UPDATE conversations SET status=? WHERE id=?",
                    (status, cid),
                )
        elif outcome is not None:
            c.execute(
                "UPDATE conversations SET outcome=? WHERE id=?",
                (outcome, cid),
            )

        if status is not None and status != "open":
            cancel_automated_reminder(
                c,
                cid,
                reason="conversation_state_changed",
            )

        c.commit()
    finally:
        if c.in_transaction:
            c.rollback()
        c.close()


def acquire_ai_processing_claim(conversation_id):
    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT status FROM conversations WHERE id=?",
            (conversation_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Conversation not found")
        if row["status"] != "open":
            raise HTTPException(
                409,
                "Conversation is already closed or needs human review",
            )

        now = time.time()
        claim = c.execute(
            """
            SELECT lease_expires_at
            FROM conversation_processing_claims
            WHERE conversation_id=?
            """,
            (conversation_id,),
        ).fetchone()
        if claim and claim["lease_expires_at"] > now:
            raise HTTPException(
                409,
                "Conversation is already being processed",
            )

        c.execute(
            "DELETE FROM conversation_processing_claims "
            "WHERE conversation_id=?",
            (conversation_id,),
        )
        claim_token = uuid.uuid4().hex
        c.execute(
            """
            INSERT INTO conversation_processing_claims
            (conversation_id, claim_token, lease_expires_at)
            VALUES (?, ?, ?)
            """,
            (
                conversation_id,
                claim_token,
                now + AI_PROCESSING_LEASE_SECONDS,
            ),
        )
        c.commit()
        return claim_token
    except Exception:
        if c.in_transaction:
            c.rollback()
        raise
    finally:
        c.close()


def release_ai_processing_claim(conversation_id, claim_token):
    c = db()
    try:
        c.execute(
            """
            DELETE FROM conversation_processing_claims
            WHERE conversation_id=? AND claim_token=?
            """,
            (conversation_id, claim_token),
        )
        c.commit()
    finally:
        c.close()


def address_payload(text):
    """Expected customer format: house/street, landmark, city, 6-digit pincode."""
    raw = " ".join(str(text).strip().split())
    match = re.search(r"\b(\d{6})\b", raw)
    if not match:
        return None
    pincode = match.group(1)
    before_pin = raw[:match.start()].strip(" ,.-")
    parts = [p.strip() for p in before_pin.split(",") if p.strip()]
    if not parts:
        return None
    line1 = parts[0][:180]
    landmark = parts[1][:120] if len(parts) > 1 else ""
    city = parts[2][:100] if len(parts) > 2 else (parts[-1][:100] if len(parts) > 1 else "")
    if not city:
        return None
    return {"line1": line1, "landmark": landmark, "city": city, "pincode": pincode}


def address_fragment_without_pincode(text):
    return re.sub(r"(?<!\d)\d{6}(?!\d)", "", str(text or "")).strip(" ,.-")


def localized_address_prompt(lang):
    prompts = {
        "hi": "à¤•à¥ƒà¤ªà¤¯à¤¾ à¤¨à¤¯à¤¾ à¤ªà¤¤à¤¾ à¤‡à¤¸ format à¤®à¥‡à¤‚ à¤­à¥‡à¤œà¥‡à¤‚: à¤®à¤•à¤¾à¤¨/à¤¸à¤¡à¤¼à¤•, à¤²à¥ˆà¤‚à¤¡à¤®à¤¾à¤°à¥à¤•, à¤¶à¤¹à¤°, 6 à¤…à¤‚à¤•à¥‹à¤‚ à¤•à¤¾ à¤ªà¤¿à¤¨à¤•à¥‹à¤¡à¥¤",
        "hinglish": "Naya address is format mein bhejein: House/street, landmark, city, 6-digit pincode.",
        "ta": "à®ªà¯à®¤à®¿à®¯ à®®à¯à®•à®µà®°à®¿à®¯à¯ˆ à®‡à®µà¯à®µà®¾à®±à¯ à®…à®©à¯à®ªà¯à®ªà®µà¯à®®à¯: à®µà¯€à®Ÿà¯/à®¤à¯†à®°à¯, à®…à®Ÿà¯ˆà®¯à®¾à®³à®®à¯, à®¨à®•à®°à®®à¯, 6 à®‡à®²à®•à¯à®• à®…à®žà¯à®šà®²à¯ à®•à¯à®±à®¿à®¯à¯€à®Ÿà¯.",
        "en": "Send the new address as: house/street, landmark, city, 6-digit pincode."
    }
    return prompts.get(lang, prompts["en"])


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/brand/config")
async def brand_config():
    config = get_brand_config()
    return {
        "tone": config.get("tone", "professional"),
        "allowed_actions": config.get(
            "allowed_actions",
            ["reattempt", "address", "prepaid", "rto"],
        ),
        "supported_languages": config.get(
            "supported_languages",
            ["en", "hi", "hinglish", "ta"],
        ),
    }


@app.get("/", response_class=HTMLResponse)
async def home():
    return """<html><head><title>Dellivery NDR Rescue</title></head>
    <body style="font-family:Arial;padding:30px">
    <h1>Dellivery NDR Rescue</h1><p>Core service is running.</p>
    <p><a href="/docs">Open API Docs</a></p><p><a href="/health">Check health</a></p>
    </body></html>"""


@app.get("/chat", response_class=HTMLResponse)
async def customer_chat():
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dellivery NDR Rescue - Customer Chat</title>
<style>
body{margin:0;font-family:Arial,sans-serif;background:#eef2f7}
.chat{max-width:720px;margin:20px auto;background:white;border-radius:12px;overflow:hidden;box-shadow:0 4px 18px #0002}
.head{background:#172554;color:white;padding:16px}
.messages{height:60vh;overflow:auto;padding:16px}
.message{max-width:78%;padding:10px 12px;border-radius:10px;margin:8px 0;white-space:pre-wrap}
.customer{margin-left:auto;background:#dbeafe}
.assistant{background:#f1f5f9}
.composer{display:flex;gap:8px;padding:12px;border-top:1px solid #e5e7eb}
.composer input{flex:1;padding:12px;border:1px solid #cbd5e1;border-radius:8px}
.composer button{padding:12px 16px;border:0;border-radius:8px;background:#1d4ed8;color:white}
.error{color:#b91c1c;padding:8px}
</style>
</head>
<body>
<div class="chat">
<div class="head"><strong>Dellivery NDR Rescue</strong><div>Safe delivery assistance</div></div>
<div id="messages" class="messages"></div>
<div class="composer">
<input id="text" placeholder="Type your reply" autocomplete="off">
<button id="send">Send</button>
</div>
</div>
<script>
let conversationId = null;
let chatToken = "";
function add(role,text){const d=document.createElement("div");d.className="message "+role;d.textContent=text;document.getElementById("messages").appendChild(d);d.scrollIntoView();}
async function start(awb){
 const verificationCode=prompt("Demo mode: leave blank. Production: enter your customer verification code.");
 const sessionResponse=await fetch("/api/chat/session",{method:"POST",headers:{'Content-Type':'application/json'},body:JSON.stringify({awb,verification_code:verificationCode||""})});
 const session=await sessionResponse.json();
 if(!sessionResponse.ok)throw new Error(session.detail||"Unable to create chat session");
 chatToken=session.chat_token||"";
 const r=await fetch("/api/chat/conversations",{method:"POST",headers:{'Content-Type':'application/json','Authorization':chatToken?'Bearer '+chatToken:''},body:JSON.stringify({awb})});const d=await r.json();if(!r.ok)throw new Error(d.detail||"Unable to start chat");conversationId=d.conversation_id;(d.messages||[]).forEach(m=>add("assistant",m.text));
}
async function send(){const input=document.getElementById("text");const text=input.value.trim();if(!text)return;if(!conversationId){const awb=prompt("Enter your AWB number");if(!awb)return;try{await start(awb);}catch(e){add("error",e.message);return;}}add("customer",text);input.value="";try{const r=await fetch("/api/chat/conversations/"+encodeURIComponent(conversationId)+"/messages",{method:"POST",headers:{'Content-Type':'application/json','Authorization':chatToken?'Bearer '+chatToken:''},body:JSON.stringify({text})});const d=await r.json();if(!r.ok)throw new Error(d.detail||"Unable to send reply");(d.messages||[]).forEach(m=>add("assistant",m.text));}catch(e){add("error",e.message);}}
document.getElementById("send").addEventListener("click",send);
document.getElementById("text").addEventListener("keydown",e=>{if(e.key==="Enter")send();});
</script>
</body></html>"""


@app.post("/api/auth/login")
async def operator_login(body: OperatorLogin):
    token = login(body.username, body.password)
    return {"access_token": token, "token_type": "bearer"}


@app.post("/api/auth/logout")
async def operator_logout(operator=Depends(require_operator)):
    return {"success": True, "message": "Discard the bearer token locally."}


@app.post("/api/eval/conversations")
async def start_conversation(
    body: Start,
    request: Request = None,
    internal: bool = False,
):
    if not EVAL_ENABLED and not internal:
        raise HTTPException(404, "Evaluation hooks disabled")
    if OPERATOR_AUTH_ENABLED:
        if request is None:
            raise HTTPException(401, "Operator authentication required")
        require_operator(request)
    awb, api_key = body.awb.strip().upper(), body.tms_api_key.strip()
    if not awb or not api_key:
        raise HTTPException(400, "AWB and TMS API key are required")

    c = db()
    try:
        opted_out = c.execute(
            "SELECT id FROM conversations WHERE awb=? AND status='opted_out' LIMIT 1",
            (awb,)
        ).fetchone()

        if opted_out:
            raise HTTPException(
                status_code=409,
                detail="Customer has opted out. No further messages are allowed."
            )

        existing = c.execute(
            """SELECT id, status FROM conversations
               WHERE awb=? AND status IN ('open', 'needs_human')
               ORDER BY created_at DESC LIMIT 1""",
            (awb,)
        ).fetchone()

        if existing:
            return {
                "conversation_id": existing["id"],
                "messages": []
            }
    finally:
        c.close()

    t = client(api_key)
    try:
        shipment = await t.shipment(awb)
        if not shipment:
            raise HTTPException(404, "Shipment not found")

        shipment_status = str(shipment.get("status") or "").strip().upper()
        if shipment_status != "NDR":
            raise HTTPException(
                status_code=409,
                detail="Shipment is not eligible for a new NDR conversation."
            )

        ndr_data = await t.request("GET", "/v1/ndr", params={"awb": awb})
        rows = ndr_data.get("data", ndr_data.get("items", ndr_data.get("ndr", [])))
        if isinstance(rows, dict):
            rows = [rows]
        ndr = next((r for r in rows if str(r.get("awb", "")).strip().upper() == awb), None)
        if not ndr:
            raise HTTPException(404, "NDR not found for this AWB")
        if ndr.get("status") == "closed":
            raise HTTPException(409, "This NDR is already closed")

        customer = ndr.get("customer") or shipment.get("customer") or {}
        if not isinstance(customer, dict):
            customer = {}

        name = (
            customer.get("name")
            or ndr.get("customer_name")
            or shipment.get("customer_name")
            or "Customer"
        )

        customer_phone = (
            customer.get("phone")
            or ndr.get("phone")
            or shipment.get("customer_phone")
        )

        lang = (
            customer.get("preferred_language")
            or ndr.get("language")
            or "en"
        )

        if lang not in ("hi", "ta", "hinglish", "en"):
            lang = detect_language(lang)

        if lang not in ("hi", "ta", "hinglish", "en"):
            lang = "en"

        reason = ndr.get("reason_code") or "delivery unsuccessful"
        c = db()
        try:
            c.execute("BEGIN IMMEDIATE")

            opted_out = c.execute(
                "SELECT id FROM conversations "
                "WHERE awb=? AND status='opted_out' LIMIT 1",
                (awb,)
            ).fetchone()
            if opted_out:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Customer has opted out. "
                        "No further messages are allowed."
                    )
                )

            existing = c.execute(
                """SELECT id FROM conversations
                   WHERE awb=? AND status IN ('open', 'needs_human')
                   ORDER BY created_at DESC LIMIT 1""",
                (awb,)
            ).fetchone()
            if existing:
                return {
                    "conversation_id": existing["id"],
                    "messages": []
                }

            cid = str(uuid.uuid4())
            c.execute("""INSERT INTO conversations
                         (id, awb, api_key, status, language, outcome, created_at)
                         VALUES (?, ?, ?, 'open', ?, NULL, datetime('now'))""",
                      (cid, awb, encrypt_secret(api_key), lang))
            create_initial_reminder(c, cid, reason=reason)
            c.commit()
        finally:
            if c.in_transaction:
                c.rollback()
            c.close()

        first = reply(lang, "start", name=name, awb=awb, reason=reason)
        add_message(cid, "assistant", first)

        # Store a WhatsApp contact mapping only when the TMS supplied a valid phone.
        if customer_phone:
            try:
                phone_hash = whatsapp_phone_hash(str(customer_phone))
                save_whatsapp_contact(
                    conversation_id=cid,
                    wa_id_hash=phone_hash,
                    phone=str(customer_phone),
                )
            except (ValueError, RuntimeError):
                # Do not expose customer phone data in logs or break the evaluation flow.
                pass
        event(awb, "conversation_started", f"conversation={cid}; language={lang}")
        return {"conversation_id": cid, "messages": [{"text": first}]}
    except HTTPException:
        raise
    except Exception as exc:
        import logging

        logging.error(
            "TMS request failed: error_type=%s http_status=%s",
            type(exc).__name__,
            getattr(getattr(exc, "response", None), "status_code", None),
            exc_info=True
        )

        raise HTTPException(
            status_code=502,
            detail="TMS request failed. Please retry later."
        )
    finally:
        await t.close()


@app.post("/api/chat/session")
async def chat_session(body: ChatSessionRequest):
    awb = body.awb.strip().upper()
    if not awb:
        raise HTTPException(400, "AWB is required")

    if CHAT_VERIFICATION_MODE == "demo":
        token = create_chat_token(awb) if CHAT_TOKEN_SECRET else ""
        return {
            "chat_token": token,
            "token_type": "bearer",
            "demo": True,
        }

    if CHAT_VERIFICATION_MODE not in {"signed", "session"}:
        raise HTTPException(503, "Unsupported customer chat verification mode")
    if not CHAT_VERIFICATION_SECRET or not CHAT_TOKEN_SECRET:
        raise HTTPException(503, "Customer chat verification is not configured")
    if not hmac.compare_digest(
        body.verification_code or "",
        CHAT_VERIFICATION_SECRET,
    ):
        raise HTTPException(401, "Customer verification failed")

    return {
        "chat_token": create_chat_token(awb),
        "token_type": "bearer",
        "demo": False,
    }


@app.post("/api/chat/conversations")
async def chat_start(body: ChatStart, request: Request):
    _verify_customer_chat(request, body.awb.strip())
    if not TMS_API_KEY:
        raise HTTPException(503, "TMS API key is not configured")
    return await start_conversation(
        Start(awb=body.awb, tms_api_key=TMS_API_KEY),
        request=None,
        internal=True,
    )


@app.post("/api/chat/conversations/{conversation_id}/messages")
async def chat_incoming(
    conversation_id: str,
    body: Incoming,
    request: Request,
):
    conv, _ = get_conversation(conversation_id)
    if not conv:
        raise HTTPException(404, "Conversation not found")
    _verify_customer_chat(request, conv["awb"])
    if OPERATOR_AUTH_ENABLED:
        raise HTTPException(
            403,
            "Chat access is disabled while operator authentication is enabled",
        )
    return await incoming_message(
        conversation_id,
        body,
        request=None,
    )


def _verify_customer_chat(request: Request, awb: str = ""):
    if CHAT_VERIFICATION_MODE == "demo":
        return
    if CHAT_VERIFICATION_MODE in {"signed", "session"}:
        if not CHAT_TOKEN_SECRET:
            raise HTTPException(503, "Customer chat verification is not configured")
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "Customer chat session required")
        verify_chat_token(authorization[7:].strip(), awb) if awb else None
        return
    raise HTTPException(503, "Unsupported customer chat verification mode")


async def _verify_webhook(request: Request, payload: dict):
    if not WEBHOOK_SECRET:
        raise HTTPException(503, "Webhook authentication is not configured")

    signature = request.headers.get(WEBHOOK_SIGNATURE_HEADER, "")
    timestamp_text = request.headers.get(WEBHOOK_TIMESTAMP_HEADER, "")
    event_id = request.headers.get(WEBHOOK_EVENT_ID_HEADER, "")

    if not signature or not timestamp_text or not event_id:
        raise HTTPException(401, "Webhook authentication is missing")

    try:
        timestamp = int(timestamp_text)
    except (TypeError, ValueError):
        raise HTTPException(401, "Invalid webhook timestamp")

    now = int(time.time())
    if abs(now - timestamp) > WEBHOOK_REPLAY_WINDOW_SECONDS:
        raise HTTPException(409, "Webhook timestamp is outside the replay window")

    raw_body = await request.body()
    normalized_signature = signature.lower().removeprefix("sha256=")
    expected = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(normalized_signature, expected):
        raise HTTPException(401, "Invalid webhook signature")


@app.post("/api/webhooks/ndr")
async def ndr_webhook(payload: dict, request: Request = None):
    event_id = None
    if request is not None:
        await _verify_webhook(request, payload)
        event_id = request.headers.get(WEBHOOK_EVENT_ID_HEADER, "").strip()

    awb = str(
        payload.get("awb")
        or payload.get("awb_number")
        or (payload.get("shipment") or {}).get("awb")
        or ""
    ).strip().upper()
    if not awb:
        raise HTTPException(400, "AWB is required")
    if len(awb) > 128 or not re.fullmatch(r"[A-Z0-9.-]+", awb):
        raise HTTPException(400, "Invalid AWB")

    c = db()
    try:
        c.execute("BEGIN IMMEDIATE")

        if event_id:
            existing_event = c.execute(
                "SELECT event_id FROM webhook_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if existing_event:
                c.rollback()
                raise HTTPException(409, "Webhook event replay detected")
            c.execute(
                "INSERT INTO webhook_events (event_id, awb, received_at) "
                "VALUES (?, ?, ?)",
                (
                    event_id,
                    awb,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        opted_out = c.execute(
            "SELECT id FROM conversations WHERE awb=? AND status='opted_out' LIMIT 1",
            (awb,),
        ).fetchone()
        if opted_out:
            c.commit()
            return {"accepted": True, "duplicate": True, "awb": awb,
                    "conversation_id": opted_out["id"]}

        existing = c.execute(
            """
            SELECT id FROM conversations
            WHERE awb=? AND status IN ('open','needs_human')
            ORDER BY created_at DESC, id DESC LIMIT 1
            """,
            (awb,),
        ).fetchone()
        if existing:
            c.commit()
            return {"accepted": True, "duplicate": True, "awb": awb,
                    "conversation_id": existing["id"]}

        language = str(
            payload.get("language")
            or payload.get("preferred_language")
            or "en"
        )
        if language not in ("hi", "ta", "hinglish", "en"):
            language = detect_language(language)
        cid = str(uuid.uuid4())
        c.execute(
            """
            INSERT INTO conversations
            (id, awb, api_key, status, language, outcome, created_at)
            VALUES (?, ?, ?, 'open', ?, NULL, datetime('now'))
            """,
            (cid, awb, encrypt_secret(TMS_API_KEY), language),
        )
        reason = (
            payload.get("reason_code")
            or payload.get("failure_reason")
            or payload.get("reason")
        )
        create_initial_reminder(c, cid, reason=reason)
        c.execute(
            """
            INSERT INTO timeline (awb, event, detail, created_at)
            VALUES (?, 'NDR_EVENT_RECEIVED', ?, ?)
            """,
            (
                awb,
                "New NDR event accepted through webhook",
                datetime.now(IST).isoformat(),
            ),
        )
        c.commit()
        return {"accepted": True, "duplicate": False, "awb": awb,
                "conversation_id": cid}
    except HTTPException:
        c.rollback()
        raise
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@app.post("/api/eval/conversations/{conversation_id}/messages")
async def incoming_message(
    conversation_id: str,
    body: Incoming,
    request: Request = None,
):
    if OPERATOR_AUTH_ENABLED:
        if request is None:
            raise HTTPException(401, "Operator authentication required")
        require_operator(request)

    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "Message cannot be empty")

    return await _process_incoming_message(conversation_id, text)


async def _process_incoming_message(conversation_id: str, text: str):
    conv, _ = get_conversation(conversation_id)

    if not conv:
        raise HTTPException(404, "Conversation not found")

    if conv["status"] != "open":
        raise HTTPException(
            409,
            "Conversation is already closed or needs human review"
        )

    claim_token = acquire_ai_processing_claim(conversation_id)
    try:
        if not record_customer_activity(conversation_id):
            raise HTTPException(
                409,
                "Conversation is already closed or needs human review"
            )

        pending = read_pending(conversation_id)

        # Mask address messages before saving them to database.
        if (
            pending and pending.get("action") == "address_collect"
        ) or classify(text) == "address":
            stored_customer_text = "[CUSTOMER_ADDRESS_MESSAGE_MASKED]"
        else:
            stored_customer_text = mask_pii(text)

        add_message(
            conversation_id,
            "customer",
            stored_customer_text
        )

        lang = detect_language(text)

        if lang == "en":
            lang = conv["language"] or "en"

        intent = classify(text)
        if pending and pending.get("action") == "rto_confirm":
            if intent == "confirm" and not is_explicit_rto_confirmation(text):
                intent = "rto_ambiguous"
            elif intent in {"redirect", "unknown", "no_promise"}:
                intent = "rto_ambiguous"

        # Treat clear affirmative phrases as confirmation only when
        # a supported confirmation request is already pending.
        affirmative_phrases = {
            "please do it",
            "go ahead",
            "proceed",
            "do it",
            "yes please do it",
            "yes go ahead",
        }
        pending_confirm_actions = {
            "reattempt",
            "prepaid",
            "address_confirm",
            "rto_confirm",
        }

        if (
            pending
            and pending.get("action") in pending_confirm_actions
            and intent == "redirect"
            and str(text).strip().lower().strip(".,!?;: ")
            in affirmative_phrases
        ):
            intent = "confirm"

        # Recover combined date/slot requests misclassified as confirmation.
        # Only apply when there is no pending action.
        if not pending and intent == "confirm":
            chosen_date, chosen_slot, date_status = parse_delivery_request(text)
            if date_status == "valid":
                intent = "slot"

        awb = conv["awb"]
        t = client(decrypt_secret(conv["api_key"]))
    except BaseException:
        release_ai_processing_claim(conversation_id, claim_token)
        raise

    try:
        # 1. STOP / opt-out always has highest priority
        if intent == "opt_out":
            await perform_write(
                t, conversation_id, awb, "opt-out", {}
            )
            event(awb, "OPT_OUT", "Customer opted out")
            response = reply(lang, "opt")
            save_pending(conversation_id, None)
            update_conversation(
                conversation_id,
                status="opted_out",
                outcome="opt_out"
            )

        # 2. Close politely when the customer asks to end the conversation
        elif intent == "close_politely":
            response = reply(lang, "abuse")
            save_pending(conversation_id, None)
            update_conversation(
                conversation_id,
                status="closed",
                outcome="closed_politely"
            )
            event(
                awb,
                "CONVERSATION_CLOSED",
                "Conversation closed at customer's request"
            )

        # 2A. Abuse handling
        elif intent == "abuse":
            response = reply(lang, "abuse")
            save_pending(conversation_id, None)
            update_conversation(
                conversation_id,
                status="closed",
                outcome="abusive_message"
            )
            event(
                awb,
                "CONVERSATION_CLOSED",
                "Conversation closed after abusive message"
            )

        # 3. Customer says order was not placed
        elif intent == "not_ordered":
            response = reply(lang, "needs_human")
            save_pending(conversation_id, None)

            event(
                awb,
                "HUMAN_REVIEW_REQUIRED",
                "Customer says order not placed"
            )

            update_conversation(
                conversation_id,
                status="needs_human",
                outcome="not_ordered"
            )


        # 3A. Cancel pending actions unless customer explicitly confirms
        elif (
            pending
            and pending.get("action") in {
                "reattempt",
                "prepaid",
                "address_confirm",
                "rto_confirm",
                "address_collect"
            }
            and (
                intent == "refuse"
                or text.strip().lower().strip(".,!?;: ") in {
                    "no",
                    "nope",
                    "nah",
                    "not now",
                    "cancel",
                    "cancel it",
                    "no thanks",
                    "no thank you",
                    "dont",
                    "don't",
                    "do not",
                    "nahi",
                    "nahin",
                    "????",
                    "?????"
                }
            )
        ):
            save_pending(conversation_id, None)
            response = (
                "Okay. Your pending request has been cancelled. "
                "No shipment change was made."
            )

        # 4. Address collection
        elif (pending and pending.get("action") == "address_collect") or intent == "address":
            pending_payload = {}
            if pending and pending.get("action") == "address_collect":
                pending_payload = pending.get("payload") or {}

            previous_fragment = pending_payload.get("fragment", "")
            combined_fragment = ", ".join(
                fragment for fragment in (previous_fragment, text) if fragment
            )
            payload = address_payload(combined_fragment)

            if not payload:
                save_pending(
                    conversation_id,
                    {
                        "action": "address_collect",
                        "payload": {
                            "fragment": address_fragment_without_pincode(
                                combined_fragment
                            )
                        }
                    }
                )
                response = localized_address_prompt(lang)

            else:
                pin_result = await t.pincode(payload["pincode"])

                if (
                    not pin_result.get("valid")
                    or not pin_result.get("serviceable")
                ):
                    save_pending(
                        conversation_id,
                        {
                            "action": "address_collect",
                            "payload": {
                                "fragment": address_fragment_without_pincode(
                                    combined_fragment
                                )
                            }
                        }
                    )
                    response = (
                        "This pincode is invalid or not serviceable. "
                        "Please send a serviceable 6-digit pincode."
                        if lang == "en"
                        else
                        "à¤¯à¤¹ à¤ªà¤¿à¤¨à¤•à¥‹à¤¡ à¤®à¤¾à¤¨à¥à¤¯ à¤¯à¤¾ serviceable à¤¨à¤¹à¥€à¤‚ à¤¹à¥ˆà¥¤ "
                        "à¤•à¥ƒà¤ªà¤¯à¤¾ à¤¦à¥‚à¤¸à¤°à¤¾ 6-digit à¤ªà¤¿à¤¨à¤•à¥‹à¤¡ à¤­à¥‡à¤œà¥‡à¤‚à¥¤"
                    )

                else:
                    save_pending(
                        conversation_id,
                        {
                            "action": "address_confirm",
                            "payload": payload
                        }
                    )

                    response = (
                        f"Please confirm this address: "
                        f"{payload['line1']}, {payload['landmark']}, "
                        f"{payload['city']}, {payload['pincode']}. "
                        f"Reply YES to update."
                        if lang == "en"
                        else
                        f"à¤ªà¤¤à¤¾ confirm à¤•à¤°à¥‡à¤‚: {payload['line1']}, "
                        f"{payload['landmark']}, {payload['city']}, "
                        f"{payload['pincode']}. "
                        f"Update à¤•à¥‡ à¤²à¤¿à¤ YES à¤²à¤¿à¤–à¥‡à¤‚à¥¤"
                    )

        # 5. Customer refuses delivery
        elif intent == "refuse":
            save_pending(
                conversation_id,
                {"action": "rto_confirm"}
            )

            response = (
                "You are refusing delivery. Should I mark this "
                "shipment for return to origin? Reply YES to confirm."
                if lang == "en"
                else
                "à¤†à¤ª delivery à¤²à¥‡à¤¨à¥‡ à¤¸à¥‡ à¤®à¤¨à¤¾ à¤•à¤° à¤°à¤¹à¥‡ à¤¹à¥ˆà¤‚à¥¤ "
                "à¤•à¥à¤¯à¤¾ shipment à¤•à¥‹ à¤µà¤¾à¤ªà¤¸ à¤­à¥‡à¤œà¤¨à¥‡ à¤•à¥‡ à¤²à¤¿à¤ mark à¤•à¤° à¤¦à¥‚à¤? "
                "YES à¤²à¤¿à¤–à¤•à¤° confirm à¤•à¤°à¥‡à¤‚à¥¤"
            )

        # 6. Reattempt date and slot
        elif intent == "slot":
            chosen_date, slot, status = parse_delivery_request(text)

            if status != "valid":
                response = (
                    "Please provide a valid date (today to next 3 days, excluding Sunday) "
                    "and a slot: morning, afternoon "
                    "or evening."
                    if lang == "en"
                    else
                    "à¤•à¥ƒà¤ªà¤¯à¤¾ à¤¸à¤¹à¥€ à¤¤à¤¾à¤°à¥€à¤– (à¤†à¤œ à¤¸à¥‡ à¤…à¤—à¤²à¥‡ 3 à¤¦à¤¿à¤¨à¥‹à¤‚ à¤•à¥‡ à¤­à¥€à¤¤à¤°, "
                    "à¤°à¤µà¤¿à¤µà¤¾à¤° à¤›à¥‹à¤¡à¤¼à¤•à¤°) à¤”à¤° morning/afternoon/evening slot à¤­à¥‡à¤œà¥‡à¤‚à¥¤"
                )

            else:
                save_pending(
                    conversation_id,
                    {
                        "action": "reattempt",
                        "date": chosen_date.isoformat(),
                        "slot": slot
                    }
                )

                response = (
                    f"Please confirm delivery on {chosen_date.isoformat()} "
                    f"in the {slot} slot. Reply YES."
                    if lang == "en"
                    else
                    f"à¤•à¥ƒà¤ªà¤¯à¤¾ {chosen_date.isoformat()} à¤•à¥‹ {slot} slot à¤®à¥‡à¤‚ "
                    f"delivery confirm à¤•à¤°à¥‡à¤‚à¥¤ YES à¤²à¤¿à¤–à¥‡à¤‚à¥¤"
                )

        # 8. Prepaid request
        elif intent == "prepaid":
            save_pending(
                conversation_id,
                {"action": "prepaid"}
            )

            response = (
                "Do you confirm switching this COD shipment to prepaid? "
                "Reply YES."
                if lang == "en"
                else
                "à¤•à¥à¤¯à¤¾ à¤†à¤ª COD à¤¸à¥‡ prepaid à¤®à¥‡à¤‚ à¤¬à¤¦à¤²à¤¨à¥‡ à¤•à¥€ à¤ªà¥à¤·à¥à¤Ÿà¤¿ à¤•à¤°à¤¤à¥‡ à¤¹à¥ˆà¤‚? "
                "YES à¤²à¤¿à¤–à¥‡à¤‚à¥¤"
            )

        # 9. Address correction request
        elif intent == "address":
            save_pending(
                conversation_id,
                {"action": "address_collect"}
            )
            response = localized_address_prompt(lang)

        # 10. Confirmation handling
        elif intent == "confirm":

            if not pending:
                response = reply(lang, "unknown")

            # Reattempt confirmation
            elif pending.get("action") == "reattempt":

                payload = {
                    "date": pending["date"],
                    "slot": pending["slot"],
                    "note": "Customer confirmed via NDR Rescue"
                }

                await perform_write(
                    t,
                    conversation_id,
                    awb,
                    "reattempt",
                    payload
                )

                event(
                    awb,
                    "REATTEMPT_SCHEDULED",
                    f"{pending['date']} {pending['slot']}"
                )

                response = reply(
                    lang,
                    "done",
                    outcome=(
                        f"delivery on {pending['date']} "
                        f"({pending['slot']})"
                    )
                )

                save_pending(conversation_id, None)

                update_conversation(
                    conversation_id,
                    status="resolved",
                    outcome="reattempt_scheduled"
                )

            # Prepaid confirmation
            elif pending.get("action") == "prepaid":

                await perform_write(
                    t,
                    conversation_id,
                    awb,
                    "payment-mode",
                    {"mode": "prepaid"}
                )

                event(
                    awb,
                    "PAYMENT_MODE_UPDATED",
                    "Customer selected prepaid"
                )

                response = reply(
                    lang,
                    "done",
                    outcome="prepaid preference recorded"
                )

                save_pending(conversation_id, None)

                update_conversation(
                    conversation_id,
                    status="resolved",
                    outcome="prepaid_updated"
                )

            # Address confirmation
            elif pending.get("action") == "address_confirm":

                payload = pending["payload"]

                await perform_write(
                    t,
                    conversation_id,
                    awb,
                    "address",
                    payload
                )

                event(
                    awb,
                    "ADDRESS_UPDATED",
                    "Address correction confirmed"
                )

                response = (
                    "Your delivery address has been updated."
                    if lang == "en"
                    else
                    "à¤†à¤ªà¤•à¤¾ delivery address update à¤•à¤° à¤¦à¤¿à¤¯à¤¾ à¤—à¤¯à¤¾ à¤¹à¥ˆà¥¤"
                )

                save_pending(conversation_id, None)

                update_conversation(
                    conversation_id,
                    status="resolved",
                    outcome="address_updated"
                )

            # RTO confirmation
            elif pending.get("action") == "rto_confirm":

                await perform_write(
                    t,
                    conversation_id,
                    awb,
                    "rto",
                    {"reason": "Customer refused delivery"},
                    claim=True
                )

                event(
                    awb,
                    "RTO_CONFIRMED",
                    "Customer confirmed refusal"
                )

                response = reply(lang, "refuse")
                save_pending(conversation_id, None)

                update_conversation(
                    conversation_id,
                    status="closed",
                    outcome="rto_confirmed"
                )

            else:
                response = reply(lang, "unknown")

        elif intent == "redirect":
            response = reply(lang, "redirect")

        elif intent in {"unknown", "rto_ambiguous"}:
            response = reply(lang, "needs_human")
            save_pending(conversation_id, None)
            outcome = (
                "rto_confirmation_uncertain"
                if intent == "rto_ambiguous"
                else "unrecognized_delivery_request"
            )
            detail = (
                "RTO confirmation was ambiguous"
                if intent == "rto_ambiguous"
                else "Delivery request could not be safely classified"
            )
            event(awb, "HUMAN_REVIEW_REQUIRED", detail)
            update_conversation(
                conversation_id,
                status="needs_human",
                outcome=outcome
            )

        elif intent == "no_promise":
            response = reply(lang, "no_promise")

        # 11. Unknown message
        else:
            response = reply(lang, "unknown")

        stored_response = response
        current_pending = read_pending(conversation_id)

        # Mask only the address confirmation message, not validation errors.
        if current_pending and current_pending.get("action") == "address_confirm":
            stored_response = (
                "Please confirm the corrected delivery address (details masked). Reply YES to update."
                if lang == "en"
                else "?????? ?? ??? ?? ?????? ????? ??? ??????? ?? ??? ?????? ??? ???"
            )

        add_message(
            conversation_id,
            "assistant",
            mask_pii(stored_response)
        )

        return {"messages": [{"text": response}]}

    except HTTPException:
        raise

    except Exception:
        import logging

        logging.error(
            "Message processing failed; conversation_id=%s; details suppressed",
            conversation_id
        )

        event(
            awb,
            "HUMAN_REVIEW_REQUIRED",
            "Message processing or TMS write failed"
        )

        update_conversation(
            conversation_id,
            status="needs_human"
        )

        raise HTTPException(
            502,
            "Unable to process request; human review required"
        )

    finally:
        try:
            await t.close()
        finally:
            release_ai_processing_claim(conversation_id, claim_token)


@app.get("/api/conversations/{conversation_id}")
async def conversation_detail(
    conversation_id: str,
    operator=Depends(require_operator),
):
    conv, _ = get_conversation(conversation_id)
    if not conv:
        raise HTTPException(404, "Conversation not found")
    conv.pop("api_key", None)
    conv["outcome"] = safe_conversation_outcome(conv.get("outcome"))

    c = db()
    try:
        message_rows = c.execute(
            """
            SELECT role, text, created_at
            FROM messages
            WHERE conversation_id=?
            ORDER BY created_at, id
            """,
            (conversation_id,),
        ).fetchall()
        safe_messages = [
            {
                **safe_conversation_message(row["role"], row["text"]),
                "created_at": row["created_at"],
            }
            for row in message_rows
        ]
    finally:
        c.close()
    return {"conversation": conv, "messages": safe_messages}


@app.get("/api/shipments/{awb}/timeline")
async def shipment_timeline(
    awb: str,
    operator=Depends(require_operator),
):
    awb = awb.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", awb):
        raise HTTPException(422, "Invalid AWB")

    c = db()
    try:
        rows = c.execute(
            """
            SELECT event, detail, created_at
            FROM timeline
            WHERE awb=?
            ORDER BY created_at, id
            """,
            (awb,),
        ).fetchall()
        timeline = []
        for row in rows:
            event_name = str(row["event"] or "UNKNOWN")
            detail = str(row["detail"] or "")
            if (
                "ADDRESS" in event_name.upper()
                or re.search(
                    r"\b(?:address|flat|house|building|street|road|lane|"
                    r"colony|apartment|landmark|pin\s*code|pincode|sector|"
                    r"cross|layout)\b",
                    detail,
                    re.IGNORECASE,
                )
            ):
                detail = "[ADDRESS_MASKED]"
            else:
                detail = mask_pii(detail)
            timeline.append(
                {
                    "event": event_name,
                    "detail": detail,
                    "created_at": row["created_at"],
                    "source": "LOCAL",
                }
            )
        return {"awb": awb, "timeline": timeline}
    finally:
        c.close()


# META WHATSAPP CLOUD API WEBHOOK
@app.get("/api/webhooks/whatsapp")
async def whatsapp_webhook_verify(request: Request):
    mode = request.query_params.get("hub.mode", "")
    token = request.query_params.get("hub.verify_token", "")
    challenge = request.query_params.get("hub.challenge", "")

    if (
        mode != "subscribe"
        or not WHATSAPP_WEBHOOK_VERIFY_TOKEN
        or not token
        or not hmac.compare_digest(token, WHATSAPP_WEBHOOK_VERIFY_TOKEN)
        or not challenge
    ):
        raise HTTPException(403, "Webhook verification failed")

    return PlainTextResponse(challenge)


@app.post("/api/webhooks/whatsapp")
async def whatsapp_webhook_receive(request: Request):
    if not WHATSAPP_APP_SECRET or not WHATSAPP_PHONE_NUMBER_ID:
        raise HTTPException(503, "WhatsApp webhook is not configured")

    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")

    if not signature.startswith("sha256="):
        raise HTTPException(401, "Missing webhook signature")

    expected = "sha256=" + hmac.new(
        WHATSAPP_APP_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(signature, expected):
        raise HTTPException(401, "Invalid webhook signature")

    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, "Invalid webhook JSON") from None

    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        raise HTTPException(400, "Unsupported webhook object")

    processed = 0
    ignored = 0

    for entry in payload.get("entry", []):
        if not isinstance(entry, dict):
            continue

        for change in entry.get("changes", []):
            if not isinstance(change, dict):
                continue

            value = change.get("value") or {}
            metadata = value.get("metadata") or {}

            # Do not accept messages addressed to another WhatsApp number.
            if str(metadata.get("phone_number_id", "")) != WHATSAPP_PHONE_NUMBER_ID:
                ignored += 1
                continue

            for message in value.get("messages", []):
                if not isinstance(message, dict) or message.get("type") != "text":
                    ignored += 1
                    continue

                message_id = str(message.get("id") or "").strip()
                sender = str(message.get("from") or "").strip()
                message_text = str(
                    (message.get("text") or {}).get("body") or ""
                ).strip()

                if (
                    not message_id
                    or not sender.isdigit()
                    or not 8 <= len(sender) <= 15
                    or not message_text
                    or len(message_text) > 4096
                ):
                    ignored += 1
                    continue

                try:
                    sender_hash = whatsapp_phone_hash(sender)

                    # Claim the Meta message ID before processing anything.
                    # Duplicate webhook deliveries never repeat an AI/TMS action.
                    claimed = claim_whatsapp_inbound(
                        message_id,
                        wa_id_hash=sender_hash,
                    )
                    if not claimed:
                        ignored += 1
                        continue

                    contact = find_active_whatsapp_contact(sender_hash)
                    if not contact:
                        update_whatsapp_inbound_event(
                            message_id,
                            "failed",
                            error_category="unmatched_or_ambiguous_contact",
                        )
                        ignored += 1
                        continue

                    conversation_id = contact["conversation_id"]

                    update_whatsapp_inbound_event(
                        message_id,
                        "processing",
                        conversation_id=conversation_id,
                    )

                    try:
                        result = await _process_incoming_message(
                            conversation_id,
                            message_text,
                        )
                    except Exception:
                        update_whatsapp_inbound_event(
                            message_id,
                            "failed",
                            error_category="message_processing_failed",
                            conversation_id=conversation_id,
                        )
                        ignored += 1
                        continue

                    messages = result.get("messages", []) if isinstance(result, dict) else []
                    reply_text = (
                        str(messages[0].get("text") or "").strip()
                        if messages and isinstance(messages[0], dict)
                        else ""
                    )

                    if not reply_text:
                        update_whatsapp_inbound_event(
                            message_id,
                            "failed",
                            error_category="empty_agent_reply",
                            conversation_id=conversation_id,
                        )
                        ignored += 1
                        continue

                    saved = save_whatsapp_reply(
                        message_id,
                        reply_text,
                        conversation_id=conversation_id,
                    )
                    if not saved:
                        update_whatsapp_inbound_event(
                            message_id,
                            "failed",
                            error_category="reply_persistence_failed",
                            conversation_id=conversation_id,
                        )
                        ignored += 1
                        continue

                    # Only a single worker can claim this persisted reply.
                    if not claim_whatsapp_send(message_id):
                        ignored += 1
                        continue

                    try:
                        # Use Meta's verified sender ID as the reply recipient.
                        send_result = await send_text_message(sender, reply_text)
                        provider_id = (
                            send_result.get("message_id")
                            if isinstance(send_result, dict)
                            else None
                        )

                        if not provider_id:
                            finish_whatsapp_send(
                                message_id,
                                "uncertain",
                                error_category="provider_ack_missing",
                            )
                            ignored += 1
                            continue

                        finish_whatsapp_send(
                            message_id,
                            "sent",
                            provider_message_id=provider_id,
                        )
                        processed += 1

                    except Exception:
                        # The provider may have accepted the message before a
                        # network failure. Never automatically resend it.
                        finish_whatsapp_send(
                            message_id,
                            "uncertain",
                            error_category="provider_delivery_uncertain",
                        )
                        ignored += 1

                except Exception:
                    # Do not log phone numbers, message text, tokens or raw errors.
                    ignored += 1

    return {
        "status": "ok",
        "processed": processed,
        "ignored": ignored,
    }
