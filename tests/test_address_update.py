import asyncio
import json

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

from app import main, security, store
from app.agent import classify


class FakeTMS:
    def __init__(self, invalid_pincodes=()):
        self.invalid_pincodes = set(invalid_pincodes)
        self.pincodes = []
        self.writes = []

    async def pincode(self, pincode):
        self.pincodes.append(pincode)
        valid = pincode not in self.invalid_pincodes
        return {"valid": valid, "serviceable": valid}

    async def write(self, awb, action, payload, key):
        self.writes.append((awb, action, payload, key))
        return {"ok": True, "action": action}

    async def close(self):
        pass


@pytest.fixture
def address_flow(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATABASE_PATH", str(tmp_path / "address.db"))
    monkeypatch.setattr(
        security,
        "ADDRESS_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii")
    )

    c = store.db()
    c.execute(
        """
        INSERT INTO conversations
        (id, awb, api_key, status, language, outcome, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("address-test", "AWB-ADDRESS-TEST", "test-key", "open", "en", None, "2026-01-01")
    )
    c.commit()
    c.close()

    fake_tms = FakeTMS(invalid_pincodes={"111111"})
    monkeypatch.setattr(main, "client", lambda key: fake_tms)
    return fake_tms, "address-test"


def send_message(conversation_id, text):
    return asyncio.run(
        main.incoming_message(
            conversation_id,
            main.Incoming(text=text)
        )
    )


def read_database_value(sql, parameters=()):
    c = store.db()
    try:
        return c.execute(sql, parameters).fetchone()
    finally:
        c.close()


def read_database_values(sql, parameters=()):
    c = store.db()
    try:
        return c.execute(sql, parameters).fetchall()
    finally:
        c.close()


def test_keyword_free_full_address_is_collected_and_written_once(address_flow):
    fake_tms, conversation_id = address_flow
    address = "24 Cedar Lane, near library, Riverton, District 1, 560001"

    assert classify(address) == "address"

    result = send_message(conversation_id, address)
    assert "Please confirm this address" in result["messages"][0]["text"]
    assert fake_tms.pincodes == ["560001"]

    stored_outcome = read_database_value(
        "SELECT outcome FROM conversations WHERE id=?",
        (conversation_id,)
    )["outcome"]
    assert "Cedar Lane" not in stored_outcome
    assert "560001" not in stored_outcome
    assert main.read_pending(conversation_id)["action"] == "address_confirm"

    stored_customer_text = read_database_value(
        "SELECT text FROM messages WHERE conversation_id=? AND role='customer'",
        (conversation_id,)
    )["text"]
    assert stored_customer_text == "[CUSTOMER_ADDRESS_MESSAGE_MASKED]"

    send_message(conversation_id, "YES")

    assert len(fake_tms.writes) == 1
    awb, action, payload, key = fake_tms.writes[0]
    assert awb == "AWB-ADDRESS-TEST"
    assert action == "address"
    assert payload["pincode"] == "560001"
    assert key == main.make_key(conversation_id, "address", payload)
    timeline_detail = read_database_value(
        "SELECT detail FROM timeline WHERE awb=? AND event='ADDRESS_UPDATED'",
        ("AWB-ADDRESS-TEST",)
    )["detail"]
    assert "560001" not in timeline_detail

    with pytest.raises(HTTPException) as error:
        send_message(conversation_id, "YES")

    assert error.value.status_code == 409
    assert len(fake_tms.writes) == 1


def test_address_is_preserved_when_pincode_arrives_later(address_flow):
    fake_tms, conversation_id = address_flow
    address_fragment = "24 Cedar Lane, near library, Riverton, District 1"

    send_message(conversation_id, address_fragment)

    pending = main.read_pending(conversation_id)
    assert pending["action"] == "address_collect"
    assert pending["payload"]["fragment"] == address_fragment

    stored_outcome = read_database_value(
        "SELECT outcome FROM conversations WHERE id=?",
        (conversation_id,)
    )["outcome"]
    assert address_fragment not in stored_outcome

    result = send_message(conversation_id, "560001")

    assert "Please confirm this address" in result["messages"][0]["text"]
    assert fake_tms.pincodes == ["560001"]
    assert main.read_pending(conversation_id)["payload"]["pincode"] == "560001"


def test_invalid_pincode_is_rejected_then_corrected_pin_is_accepted(address_flow):
    fake_tms, conversation_id = address_flow
    send_message(
        conversation_id,
        "24 Cedar Lane, near library, Riverton, District 1"
    )

    invalid_result = send_message(conversation_id, "111111")

    assert "invalid or not serviceable" in invalid_result["messages"][0]["text"]
    pending = main.read_pending(conversation_id)
    assert pending["action"] == "address_collect"
    assert pending["payload"]["fragment"] == (
        "24 Cedar Lane, near library, Riverton, District 1"
    )

    corrected_result = send_message(conversation_id, "560001")

    assert "Please confirm this address" in corrected_result["messages"][0]["text"]
    assert fake_tms.pincodes == ["111111", "560001"]
    assert main.read_pending(conversation_id)["payload"]["pincode"] == "560001"

    send_message(conversation_id, "YES")

    assert len(fake_tms.writes) == 1
    assert fake_tms.writes[0][1] == "address"
    assert fake_tms.writes[0][2]["pincode"] == "560001"
    assert "111111" not in json.dumps(fake_tms.writes[0][2])
    stored_customer_texts = read_database_values(
        """
        SELECT text FROM messages
        WHERE conversation_id=? AND role='customer'
        ORDER BY id
        """,
        (conversation_id,)
    )
    assert [row["text"] for row in stored_customer_texts] == [
        "[CUSTOMER_ADDRESS_MESSAGE_MASKED]",
        "[CUSTOMER_ADDRESS_MESSAGE_MASKED]",
        "[CUSTOMER_ADDRESS_MESSAGE_MASKED]",
        "YES",
    ]
