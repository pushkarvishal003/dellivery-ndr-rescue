import hashlib
import json
import re
import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .config import EVAL_ENABLED
from .tms import TMSClient
from .store import db, event, add_message, get_conversation
from .agent import detect_language, classify, reply
from .security import mask_pii, encrypt_address, decrypt_address, encrypt_secret, decrypt_secret

app = FastAPI(title="Dellivery NDR Rescue")
from .dashboard import router as dashboard_router
app.include_router(dashboard_router)
IST = ZoneInfo("Asia/Kolkata")


class Start(BaseModel):
    awb: str
    tms_api_key: str


class Incoming(BaseModel):
    text: str


def client(key):
    return TMSClient(key)


def make_key(cid, action, payload):
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(f"{cid}:{action}:{raw}".encode()).hexdigest()


def parse_delivery_request(text):
    t = str(text or "").lower().strip()
    today = datetime.now(IST).date()
    chosen_date = None

    if "day after tomorrow" in t or "parso" in t or "à¤ªà¤°à¤¸à¥‹à¤‚" in t:
        chosen_date = today + timedelta(days=2)
    elif "tomorrow" in t or "kal" in t or "à¤•à¤²" in t:
        chosen_date = today + timedelta(days=1)
    elif "today" in t or "aaj" in t or "à¤†à¤œ" in t:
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

    if any(x in t for x in ("morning", "subah", "à¤¸à¥à¤¬à¤¹", "à®•à®¾à®²à¯ˆ")):
        slot = "morning"
    elif any(x in t for x in ("afternoon", "dopahar", "à¤¦à¥‹à¤ªà¤¹à¤°")):
        slot = "afternoon"
    elif any(x in t for x in ("evening", "shaam", "à¤¶à¤¾à¤®", "à®®à®¾à®²à¯ˆ")):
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
        if pending and pending.get("action") == "address_confirm":
            stored = dict(pending)
            stored["payload"] = encrypt_address(
                json.dumps(pending["payload"], ensure_ascii=False)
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

            if value.get("action") == "address_confirm" and value.get("_encrypted"):
                value["payload"] = json.loads(decrypt_address(value["payload"]))
                value.pop("_encrypted", None)

            return value
        except (ValueError, TypeError):
            return None
    finally:
        c.close()


async def perform_write(t, cid, awb, action, payload):
    key = make_key(cid, action, payload)
    c = db()
    try:
        old = c.execute("SELECT result FROM writes WHERE idempotency_key=?", (key,)).fetchone()
        if old:
            return json.loads(old["result"])
    finally:
        c.close()

    result = await t.write(awb, action, payload, key)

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
        c.execute("""INSERT OR IGNORE INTO writes
                     (idempotency_key, awb, action, result) VALUES (?, ?, ?, ?)""",
                  (key, awb, action, json.dumps(stored_result, default=str)))
        c.commit()
    finally:
        c.close()
    return result


def update_conversation(cid, status=None, outcome=None):
    c = db()
    try:
        if status is not None and outcome is not None:
            c.execute("UPDATE conversations SET status=?, outcome=? WHERE id=?", (status, outcome, cid))
        elif status is not None:
            c.execute("UPDATE conversations SET status=? WHERE id=?", (status, cid))
        elif outcome is not None:
            c.execute("UPDATE conversations SET outcome=? WHERE id=?", (outcome, cid))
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


@app.get("/", response_class=HTMLResponse)
async def home():
    return """<html><head><title>Dellivery NDR Rescue</title></head>
    <body style="font-family:Arial;padding:30px">
    <h1>Dellivery NDR Rescue</h1><p>Core service is running.</p>
    <p><a href="/docs">Open API Docs</a></p><p><a href="/health">Check health</a></p>
    </body></html>"""


@app.post("/api/eval/conversations")
async def start_conversation(body: Start):
    if not EVAL_ENABLED:
        raise HTTPException(404, "Evaluation hooks disabled")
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

        customer = shipment.get("customer") or {}
        if not isinstance(customer, dict):
            customer = {}

        name = (
            customer.get("name")
            or shipment.get("customer_name")
            or ndr.get("customer_name")
            or "Customer"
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
        cid = str(uuid.uuid4())

        c = db()
        try:
            c.execute("""INSERT INTO conversations
                         (id, awb, api_key, status, language, outcome, created_at)
                         VALUES (?, ?, ?, 'open', ?, NULL, datetime('now'))""",
                      (cid, awb, encrypt_secret(api_key), lang))
            c.commit()
        finally:
            c.close()

        first = reply(lang, "start", name=name, awb=awb, reason=reason)
        add_message(cid, "assistant", first)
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


@app.post("/api/eval/conversations/{conversation_id}/messages")
async def incoming_message(conversation_id: str, body: Incoming):
    conv, _ = get_conversation(conversation_id)

    if not conv:
        raise HTTPException(404, "Conversation not found")

    if conv["status"] != "open":
        raise HTTPException(
            409,
            "Conversation is already closed or needs human review"
        )

    text = (body.text or "").strip()

    if not text:
        raise HTTPException(400, "Message cannot be empty")

    pending = read_pending(conversation_id)

    # Mask address messages before saving them to database.
    if pending and pending.get("action") == "address_collect":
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
    awb = conv["awb"]
    t = client(decrypt_secret(conv["api_key"]))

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

        # 2. Abuse handling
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
            response = (
                "à¤†à¤ªà¤•à¥€ à¤œà¤¾à¤¨à¤•à¤¾à¤°à¥€ à¤•à¥‡ à¤²à¤¿à¤ à¤§à¤¨à¥à¤¯à¤µà¤¾à¤¦à¥¤ "
                "à¤¹à¤®à¤¾à¤°à¥€ à¤Ÿà¥€à¤® à¤†à¤ªà¤•à¥‡ à¤‘à¤°à¥à¤¡à¤° à¤•à¥€ à¤œà¤¾à¤à¤š à¤•à¤°à¥‡à¤—à¥€à¥¤ "
                "à¤«à¤¿à¤²à¤¹à¤¾à¤² à¤¹à¤® à¤¡à¤¿à¤²à¥€à¤µà¤°à¥€ à¤ªà¥à¤°à¤•à¥à¤°à¤¿à¤¯à¤¾ à¤°à¥‹à¤•à¤•à¤° "
                "à¤‡à¤¸ à¤®à¤¾à¤®à¤²à¥‡ à¤•à¥‹ Human Team à¤•à¥‡ à¤ªà¤¾à¤¸ à¤­à¥‡à¤œ à¤°à¤¹à¥‡ à¤¹à¥ˆà¤‚à¥¤"
            )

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
        elif pending and pending.get("action") == "address_collect":
            payload = address_payload(text)

            if not payload:
                response = localized_address_prompt(lang)

            else:
                pin_result = await t.pincode(payload["pincode"])

                if (
                    not pin_result.get("valid")
                    or not pin_result.get("serviceable")
                ):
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

        # 6. Customer confirms RTO
        elif (
            pending
            and pending.get("action") == "rto_confirm"
            and intent == "confirm"
        ):
            await perform_write(
                t,
                conversation_id,
                awb,
                "rto",
                {"reason": "Customer refused delivery"}
            )

            event(awb, "RTO_CONFIRMED", "Customer confirmed refusal")
            response = reply(lang, "refuse")
            save_pending(conversation_id, None)

            update_conversation(
                conversation_id,
                status="closed",
                outcome="rto_confirmed"
            )

        # 7. Reattempt date and slot
        elif intent == "slot":
            chosen_date, slot, status = parse_delivery_request(text)

            if status != "valid":
                response = (
                    "Please provide a valid date (today to next 3 days, "
                    "excluding Sunday) and a slot: morning, afternoon "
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
                    f"Address correction confirmed; "
                    f"pincode {payload['pincode']}"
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
                    {"reason": "Customer refused delivery"}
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
        await t.close()
@app.get("/api/conversations/{conversation_id}")
async def conversation_detail(conversation_id: str):
    conv, messages = get_conversation(conversation_id)
    if not conv:
        raise HTTPException(404, "Conversation not found")
    conv.pop("api_key", None)
    return {"conversation": conv, "messages": messages}


@app.get("/api/shipments/{awb}/timeline")
async def shipment_timeline(awb: str):
    c = db()
    try:
        rows = c.execute("""SELECT event, detail, created_at FROM timeline
                            WHERE awb=? ORDER BY id""", (awb,)).fetchall()
        return {"awb": awb, "timeline": [dict(row) for row in rows]}
    finally:
        c.close()
