import asyncio

import pytest
from fastapi import HTTPException

from app import main, store


class FakeTMS:
    async def close(self):
        pass


def install_message_fakes(monkeypatch, pending=None):
    state = {
        "pending": pending,
        "status": "open",
        "outcome": None,
        "writes": [],
        "events": [],
        "messages": [],
    }
    conversation = {
        "id": "test-rto-conversation",
        "awb": "TEST-RTO-001",
        "api_key": "test-key",
        "status": "open",
        "language": "en",
    }

    monkeypatch.setattr(
        main,
        "get_conversation",
        lambda cid: (dict(conversation, status=state["status"]), []),
    )
    monkeypatch.setattr(main, "read_pending", lambda cid: state["pending"])
    monkeypatch.setattr(main, "record_customer_activity", lambda cid: True)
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
    monkeypatch.setattr(main, "decrypt_secret", lambda value: value)
    monkeypatch.setattr(main, "client", lambda key: FakeTMS())
    monkeypatch.setattr(
        main,
        "save_pending",
        lambda cid, value: state.update(pending=value),
    )
    monkeypatch.setattr(
        main,
        "update_conversation",
        lambda cid, status=None, outcome=None: state.update(
            status=status if status is not None else state["status"],
            outcome=outcome if outcome is not None else state["outcome"],
        ),
    )
    monkeypatch.setattr(
        main,
        "event",
        lambda awb, name, detail="": state["events"].append((name, detail)),
    )
    monkeypatch.setattr(
        main,
        "add_message",
        lambda cid, role, text: state["messages"].append((role, text)),
    )

    async def fake_write(*args, **kwargs):
        state["writes"].append((args, kwargs))
        return {"ok": True}

    monkeypatch.setattr(main, "perform_write", fake_write)
    return state


def test_not_ordered_is_handed_to_human_without_rto_write(monkeypatch):
    state = install_message_fakes(monkeypatch)

    asyncio.run(
        main.incoming_message(
            "test-rto-conversation",
            main.Incoming(text="I did not order this"),
        )
    )

    assert state["status"] == "needs_human"
    assert state["outcome"] == "not_ordered"
    assert state["writes"] == []
    assert state["pending"] is None


def test_unclassified_delivery_request_is_handed_to_human(monkeypatch):
    state = install_message_fakes(monkeypatch)

    asyncio.run(
        main.incoming_message(
            "test-rto-conversation",
            main.Incoming(text="The delivery details do not look right"),
        )
    )

    assert state["status"] == "needs_human"
    assert state["outcome"] == "unrecognized_delivery_request"
    assert state["writes"] == []


@pytest.mark.parametrize(
    "message",
    [
        "Pagal ho kya, baar baar message kyun",
        "Tum log bekaar ho, dimaag mat khao",
        "तुम लोग बेकार हो, परेशान मत करो।",
        "நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்.",
        "This is the worst company, go to hell",
    ],
)
def test_polite_closure_closes_without_shipment_write(monkeypatch, message):
    state = install_message_fakes(monkeypatch)

    asyncio.run(
        main.incoming_message(
            "test-rto-conversation",
            main.Incoming(text=message),
        )
    )

    assert state["status"] == "closed"
    assert state["outcome"] in {"closed_politely", "abusive_message"}
    assert state["writes"] == []


@pytest.mark.parametrize(
    "message",
    ["okay", "sure", "correct", "maybe", "Can I get a refund?"],
)
def test_ambiguous_rto_response_is_handed_to_human(monkeypatch, message):
    state = install_message_fakes(
        monkeypatch,
        pending={"action": "rto_confirm"},
    )

    asyncio.run(
        main.incoming_message(
            "test-rto-conversation",
            main.Incoming(text=message),
        )
    )

    assert state["status"] == "needs_human"
    assert state["outcome"] == "rto_confirmation_uncertain"
    assert state["writes"] == []
    assert state["pending"] is None
    assert any(name == "HUMAN_REVIEW_REQUIRED" for name, _ in state["events"])


def test_explicit_rto_confirmation_is_the_only_confirmation_that_writes(monkeypatch):
    state = install_message_fakes(
        monkeypatch,
        pending={"action": "rto_confirm"},
    )

    asyncio.run(
        main.incoming_message(
            "test-rto-conversation",
            main.Incoming(text="Yes, correct"),
        )
    )

    assert len(state["writes"]) == 1
    assert state["writes"][0][0][3] == "rto"
    assert state["writes"][0][1] == {"claim": True}
    assert state["status"] == "closed"
    assert state["outcome"] == "rto_confirmed"


def test_rto_write_claim_prevents_concurrent_duplicate_requests(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(store, "DATABASE_PATH", str(tmp_path / "rto.sqlite"))
    entered_write = asyncio.Event()
    release_write = asyncio.Event()

    class DelayedTMS:
        def __init__(self):
            self.write_count = 0

        async def write(self, awb, action, payload, key):
            self.write_count += 1
            entered_write.set()
            await release_write.wait()
            return {"ok": True}

    async def run():
        tms = DelayedTMS()
        write = asyncio.create_task(
            main.perform_write(
                tms,
                "test-rto-conversation",
                "TEST-RTO-001",
                "rto",
                {"reason": "Customer refused delivery"},
                claim=True,
            )
        )
        await entered_write.wait()

        with pytest.raises(HTTPException) as exc:
            await main.perform_write(
                tms,
                "test-rto-conversation",
                "TEST-RTO-001",
                "rto",
                {"reason": "Customer refused delivery"},
                claim=True,
            )
        assert exc.value.status_code == 409

        connection = store.db()
        try:
            assert connection.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 0
            assert connection.execute(
                "SELECT COUNT(*) FROM rto_write_claims"
            ).fetchone()[0] == 1
        finally:
            connection.close()

        release_write.set()
        await write

        connection = store.db()
        try:
            assert connection.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 1
            assert connection.execute(
                "SELECT COUNT(*) FROM rto_write_claims"
            ).fetchone()[0] == 0
        finally:
            connection.close()

        # A retry after successful completion reuses the recorded result.
        await main.perform_write(
            tms,
            "test-rto-conversation",
            "TEST-RTO-001",
            "rto",
            {"reason": "Customer refused delivery"},
            claim=True,
        )
        assert tms.write_count == 1

    asyncio.run(run())
