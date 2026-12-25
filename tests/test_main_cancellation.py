import asyncio
import pytest
from app import main


class FakeTMS:
    async def close(self):
        pass


@pytest.mark.parametrize(
    "pending_action,message",
    [
        ("reattempt", "NO"),
        ("prepaid", "NO"),
        ("address_confirm", "NO"),
        ("rto_confirm", "NO"),
        ("address_collect", "NO"),
        ("address_confirm", "I don't want to update this address"),
    ],
)
def test_pending_action_cancellation_does_not_write_to_tms(
    monkeypatch, pending_action, message
):
    state = {
        "pending": {"action": pending_action},
        "writes": [],
        "saved_messages": [],
    }

    conversation = {
        "id": "test-conversation",
        "awb": "TEST-AWB-001",
        "api_key": "test-key",
        "status": "open",
        "language": "en",
        "outcome": None,
    }

    monkeypatch.setattr(
        main,
        "get_conversation",
        lambda cid: (conversation.copy(), []),
    )

    monkeypatch.setattr(
        main,
        "read_pending",
        lambda cid: state["pending"],
    )
    monkeypatch.setattr(
        main,
        "record_customer_activity",
        lambda cid: True,
    )
    monkeypatch.setattr(
        main,
        "acquire_ai_processing_claim",
        lambda cid: "test-claim",
    )
    monkeypatch.setattr(
        main,
        "release_ai_processing_claim",
        lambda cid, token: None,
    )

    def fake_save_pending(cid, pending):
        state["pending"] = pending

    monkeypatch.setattr(main, "save_pending", fake_save_pending)

    def fake_add_message(cid, role, text):
        state["saved_messages"].append((role, text))

    monkeypatch.setattr(main, "add_message", fake_add_message)
    monkeypatch.setattr(main, "client", lambda key: FakeTMS())

    async def fake_perform_write(*args, **kwargs):
        state["writes"].append((args, kwargs))
        return {}

    monkeypatch.setattr(main, "perform_write", fake_perform_write)

    result = asyncio.run(
        main.incoming_message(
            "test-conversation",
            main.Incoming(text=message),
        )
    )

    assert state["pending"] is None
    assert state["writes"] == []
    assert "cancelled" in result["messages"][0]["text"].lower()
    assert "No shipment change was made." in result["messages"][0]["text"]
    assert any(role == "assistant" for role, text in state["saved_messages"])
