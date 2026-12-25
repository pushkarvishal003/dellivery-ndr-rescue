import os
from pathlib import Path

import httpx
from dotenv import load_dotenv

# Load the project's .env without printing any secrets.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env")

WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
WHATSAPP_API_VERSION = os.getenv("WHATSAPP_API_VERSION", "v25.0").strip()
WHATSAPP_TEMPLATE_NAME = os.getenv("WHATSAPP_TEMPLATE_NAME", "").strip()
WHATSAPP_TEMPLATE_LANGUAGE = os.getenv("WHATSAPP_TEMPLATE_LANGUAGE", "en_US").strip()


async def send_template_message(
    recipient: str,
    customer_name: str,
    order_id: str,
    order_date: str,
) -> dict:
    """Send a WhatsApp template message using Meta Cloud API."""

    if not all([
        WHATSAPP_ACCESS_TOKEN,
        WHATSAPP_PHONE_NUMBER_ID,
        WHATSAPP_API_VERSION,
        WHATSAPP_TEMPLATE_NAME,
        WHATSAPP_TEMPLATE_LANGUAGE,
    ]):
        raise RuntimeError("WhatsApp configuration is incomplete. Check .env.")

    recipient = "".join(ch for ch in recipient if ch.isdigit())
    if not recipient:
        raise ValueError("A valid recipient phone number is required.")

    url = (
        f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/"
        f"{WHATSAPP_PHONE_NUMBER_ID}/messages"
    )

    headers = {
        "Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }

    payload = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "template",
        "template": {
            "name": WHATSAPP_TEMPLATE_NAME,
            "language": {"code": WHATSAPP_TEMPLATE_LANGUAGE},
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": customer_name},
                        {"type": "text", "text": order_id},
                        {"type": "text", "text": order_date},
                    ],
                }
            ],
        },
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            response = await client.post(
                url,
                headers=headers,
                json=payload,
            )
        except httpx.RequestError as exc:
            raise RuntimeError(
                f"WhatsApp network request failed: {type(exc).__name__}"
            ) from None

    if response.is_error:
        # Do not print or expose the access token.
        try:
            error_data = response.json().get("error", {})
            error_message = error_data.get("message", "Meta API request failed")
            error_code = error_data.get("code", "unknown")
        except (ValueError, AttributeError):
            error_message = "Meta API request failed"
            error_code = "unknown"

        raise RuntimeError(
            f"WhatsApp API error: HTTP {response.status_code}, "
            f"code {error_code}: {error_message}"
        )

    try:
        result = response.json()
    except ValueError:
        raise RuntimeError("WhatsApp API returned an invalid response.") from None

    messages = result.get("messages", [])
    if not messages:
        raise RuntimeError("Meta accepted no message ID in its response.")

    return {
        "status": "accepted",
        "message_id": messages[0].get("id"),
    }


async def send_text_message(recipient: str, text: str) -> dict:
    """Send a free-form WhatsApp reply within an active customer service window."""
    if not WHATSAPP_ACCESS_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        raise RuntimeError("WhatsApp API configuration is incomplete.")

    recipient = "".join(ch for ch in str(recipient) if ch.isdigit())
    text = str(text or "").strip()

    if not recipient or not 8 <= len(recipient) <= 15:
        raise ValueError("A valid WhatsApp recipient is required.")
    if not text:
        raise ValueError("WhatsApp message text cannot be empty.")
    if len(text) > 4096:
        raise ValueError("WhatsApp message exceeds the text length limit.")

    url = (
        f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/"
        f"{WHATSAPP_PHONE_NUMBER_ID}/messages"
    )
    headers = {
        "Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient,
        "type": "text",
        "text": {"preview_url": False, "body": text},
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            response = await client.post(url, headers=headers, json=payload)
        except httpx.RequestError as exc:
            raise RuntimeError(
                f"WhatsApp network request failed: {type(exc).__name__}"
            ) from None

    if response.is_error:
        try:
            error_data = response.json().get("error", {})
            error_code = error_data.get("code", "unknown")
            error_type = error_data.get("type", "unknown")
        except (ValueError, AttributeError):
            error_code = "unknown"
            error_type = "unknown"

        raise RuntimeError(
            f"WhatsApp API error: HTTP {response.status_code}, "
            f"type {error_type}, code {error_code}"
        )

    try:
        result = response.json()
    except ValueError:
        raise RuntimeError("WhatsApp API returned an invalid response.") from None

    messages = result.get("messages", [])
    if not messages or not messages[0].get("id"):
        raise RuntimeError("Meta accepted no message ID in its response.")

    return {
        "status": "accepted",
        "message_id": messages[0]["id"],
    }
