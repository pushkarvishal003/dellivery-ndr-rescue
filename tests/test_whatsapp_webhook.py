import hashlib
import hmac
import json

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import main, security, store


@pytest.fixture
def webhook_setup(tmp_path, monkeypatch):
    # Isolated database: never touches the real project database.
    monkeypatch.setattr(store, "DATABASE_PATH", str(tmp_path / "webhook_test.db"))
    monkeypatch.setattr(
        security,
        "ADDRESS_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )

    c = store.db()
    c.close()

    monkeypatch.setattr(main, "WHATSAPP_APP_SECRET", "test-app-secret")
    monkeypatch.setattr(main, "WHATSAPP_WEBHOOK_VERIFY_TOKEN", "test-verify-token")
    monkeypatch.setattr(main, "WHATSAPP_PHONE_NUMBER_ID", "test-phone-number-id")

    return TestClient(main.app)


def make_payload(sender="919876543210", message_id="wamid.test.001",
                 phone_number_id="test-phone-number-id", body="Hello"):
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "changes": [{
                "field": "messages",
                "value": {
                    "metadata": {"phone_number_id": phone_number_id},
                    "messages": [{
                        "from": sender,
                        "id": message_id,
                        "timestamp": "1760000000",
                        "type": "text",
                        "text": {"body": body},
                    }],
                },
            }],
        }],
    }


def signed_post(client, payload):
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(
        b"test-app-secret",
        raw,
        hashlib.sha256,
    ).hexdigest()

    return client.post(
        "/api/webhooks/whatsapp",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=" + signature,
        },
    )


def add_active_contact(sender="919876543210"):
    conversation_id = "test-conversation-001"
    c = store.db()
    try:
        c.execute(
            """
            INSERT INTO conversations
            (id, awb, api_key, status, language, outcome, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation_id,
                "TEST-AWB-001",
                "test-key",
                "open",
                "en",
                None,
                "2026-12-25T10:00:00+00:00",
            ),
        )
        c.commit()
    finally:
        c.close()

    store.save_whatsapp_contact(
        conversation_id,
        security.whatsapp_phone_hash(sender),
        sender,
    )
    return conversation_id


def test_webhook_verification_valid_and_invalid(webhook_setup):
    client = webhook_setup

    valid = client.get(
        "/api/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "test-verify-token",
            "hub.challenge": "challenge-123",
        },
    )
    assert valid.status_code == 200
    assert valid.text == "challenge-123"

    invalid = client.get(
        "/api/webhooks/whatsapp",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong-token",
            "hub.challenge": "challenge-123",
        },
    )
    assert invalid.status_code == 403


def test_invalid_signature_is_rejected(webhook_setup):
    response = webhook_setup.post(
        "/api/webhooks/whatsapp",
        json=make_payload(),
        headers={"X-Hub-Signature-256": "sha256=invalid"},
    )
    assert response.status_code == 401


def test_wrong_phone_number_id_is_ignored(webhook_setup, monkeypatch):
    called = {"processor": 0, "sender": 0}

    async def fake_processor(*args, **kwargs):
        called["processor"] += 1
        return {"messages": [{"text": "Test reply"}]}

    async def fake_sender(*args, **kwargs):
        called["sender"] += 1
        return {"message_id": "wamid.fake"}

    monkeypatch.setattr(main, "_process_incoming_message", fake_processor)
    monkeypatch.setattr(main, "send_text_message", fake_sender)

    response = signed_post(
        webhook_setup,
        make_payload(phone_number_id="wrong-phone-id"),
    )

    assert response.status_code == 200
    assert response.json()["processed"] == 0
    assert called == {"processor": 0, "sender": 0}


def test_successful_message_and_duplicate_are_idempotent(
    webhook_setup, monkeypatch
):
    sender = "919876543210"
    conversation_id = add_active_contact(sender)

    calls = {"processor": 0, "sender": 0}

    async def fake_processor(cid, text):
        calls["processor"] += 1
        assert cid == conversation_id
        assert text == "Hello"
        return {"messages": [{"text": "Please confirm your delivery slot."}]}

    async def fake_sender(recipient, text):
        calls["sender"] += 1
        assert recipient == sender
        assert text == "Please confirm your delivery slot."
        return {"message_id": "wamid.fake.accepted"}

    monkeypatch.setattr(main, "_process_incoming_message", fake_processor)
    monkeypatch.setattr(main, "send_text_message", fake_sender)

    payload = make_payload()

    first = signed_post(webhook_setup, payload)
    assert first.status_code == 200
    assert first.json()["processed"] == 1

    duplicate = signed_post(webhook_setup, payload)
    assert duplicate.status_code == 200
    assert duplicate.json()["processed"] == 0

    assert calls == {"processor": 1, "sender": 1}

    c = store.db()
    try:
        row = c.execute(
            """
            SELECT status, send_status, provider_message_id
            FROM whatsapp_inbound_events
            WHERE message_id = ?
            """,
            ("wamid.test.001",),
        ).fetchone()
    finally:
        c.close()

    assert row["status"] == "processed"
    assert row["send_status"] == "sent"
    assert row["provider_message_id"] == "wamid.fake.accepted"


def test_unknown_contact_is_not_processed_or_sent(
    webhook_setup, monkeypatch
):
    calls = {"processor": 0, "sender": 0}

    async def fake_processor(*args, **kwargs):
        calls["processor"] += 1
        return {"messages": [{"text": "Should not happen"}]}

    async def fake_sender(*args, **kwargs):
        calls["sender"] += 1
        return {"message_id": "wamid.fake"}

    monkeypatch.setattr(main, "_process_incoming_message", fake_processor)
    monkeypatch.setattr(main, "send_text_message", fake_sender)

    response = signed_post(
        webhook_setup,
        make_payload(message_id="wamid.unknown.001"),
    )

    assert response.status_code == 200
    assert response.json()["processed"] == 0
    assert calls == {"processor": 0, "sender": 0}

    c = store.db()
    try:
        row = c.execute(
            """
            SELECT status, error_category
            FROM whatsapp_inbound_events
            WHERE message_id = ?
            """,
            ("wamid.unknown.001",),
        ).fetchone()
    finally:
        c.close()

    assert row["status"] == "failed"
    assert row["error_category"] == "unmatched_or_ambiguous_contact"



def test_ambiguous_contact_is_never_processed(webhook_setup, monkeypatch):
    sender = "919876543210"
    add_active_contact(sender)

    # Create a second open conversation for the same hashed sender.
    second_id = "test-conversation-002"
    c = store.db()
    try:
        c.execute(
            """
            INSERT INTO conversations
            (id, awb, api_key, status, language, outcome, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                second_id,
                "TEST-AWB-002",
                "test-key",
                "open",
                "en",
                None,
                "2026-12-25T10:01:00+00:00",
            ),
        )
        c.commit()
    finally:
        c.close()

    store.save_whatsapp_contact(
        second_id,
        security.whatsapp_phone_hash(sender),
        sender,
    )

    calls = {"processor": 0, "sender": 0}

    async def fake_processor(*args, **kwargs):
        calls["processor"] += 1
        return {"messages": [{"text": "Must not be sent"}]}

    async def fake_sender(*args, **kwargs):
        calls["sender"] += 1
        return {"message_id": "wamid.fake"}

    monkeypatch.setattr(main, "_process_incoming_message", fake_processor)
    monkeypatch.setattr(main, "send_text_message", fake_sender)

    response = signed_post(
        webhook_setup,
        make_payload(message_id="wamid.ambiguous.001"),
    )

    assert response.status_code == 200
    assert response.json()["processed"] == 0
    assert calls == {"processor": 0, "sender": 0}


def test_uncertain_provider_delivery_is_not_retried(
    webhook_setup, monkeypatch
):
    sender = "919876543210"
    add_active_contact(sender)

    calls = {"processor": 0, "sender": 0}

    async def fake_processor(cid, text):
        calls["processor"] += 1
        return {"messages": [{"text": "Delivery update"}]}

    async def uncertain_sender(recipient, text):
        calls["sender"] += 1
        raise TimeoutError("Simulated ambiguous provider response")

    monkeypatch.setattr(main, "_process_incoming_message", fake_processor)
    monkeypatch.setattr(main, "send_text_message", uncertain_sender)

    payload = make_payload(message_id="wamid.uncertain.001")

    first = signed_post(webhook_setup, payload)
    assert first.status_code == 200
    assert first.json()["processed"] == 0

    duplicate = signed_post(webhook_setup, payload)
    assert duplicate.status_code == 200
    assert duplicate.json()["processed"] == 0

    # No duplicate AI action and no duplicate provider send.
    assert calls == {"processor": 1, "sender": 1}

    c = store.db()
    try:
        row = c.execute(
            """
            SELECT status, send_status
            FROM whatsapp_inbound_events
            WHERE message_id = ?
            """,
            ("wamid.uncertain.001",),
        ).fetchone()
    finally:
        c.close()

    assert row["status"] == "processed"
    assert row["send_status"] == "uncertain"


def test_malformed_signed_json_is_rejected(webhook_setup):
    raw = b'{"object":'
    signature = hmac.new(
        b"test-app-secret",
        raw,
        hashlib.sha256,
    ).hexdigest()

    response = webhook_setup.post(
        "/api/webhooks/whatsapp",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=" + signature,
        },
    )

    assert response.status_code == 400
