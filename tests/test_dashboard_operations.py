import asyncio
import time

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from fastapi import HTTPException

from app import dashboard, main, security, store


@pytest.fixture
def temporary_ops_database(tmp_path, monkeypatch):
    monkeypatch.setattr(
        store,
        "DATABASE_PATH",
        str(tmp_path / "operations.sqlite")
    )
    monkeypatch.setattr(main, "EVAL_ENABLED", True)
    monkeypatch.setattr(
        security,
        "ADDRESS_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii")
    )
    return tmp_path / "operations.sqlite"


def insert_conversation(
    conversation_id,
    awb,
    status,
    outcome=None,
    reminder=None,
    created_at="2026-12-23 12:00:00",
):
    connection = store.db()
    connection.execute(
        """
        INSERT INTO conversations
        (id, awb, api_key, status, language, outcome, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            conversation_id,
            awb,
            "mock-only",
            status,
            "en",
            outcome,
            created_at
        )
    )
    if reminder:
        connection.execute(
            """
            INSERT INTO conversation_reminders
            (conversation_id, state, due_at, reminded_at, handed_off_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (conversation_id, *reminder)
        )
    connection.commit()
    connection.close()


def query_one(sql, parameters=()):
    connection = store.db()
    try:
        return connection.execute(sql, parameters).fetchone()
    finally:
        connection.close()


def test_open_takeover_is_atomic_and_repeated_request_is_idempotent(
    temporary_ops_database
):
    now = time.time()
    insert_conversation(
        "open-takeover",
        "TEST-OPEN-TAKEOVER",
        "open",
        reminder=("waiting_reply", now + 3600, now - 60, None)
    )

    with TestClient(main.app) as client:
        first = client.post(
            "/api/ops/conversations/open-takeover/takeover"
        )
        assert first.status_code == 200
        assert first.json()["status"] == "needs_human"

        reminder_after_first = query_one(
            "SELECT state, due_at, reminded_at, handed_off_at "
            "FROM conversation_reminders WHERE conversation_id=?",
            ("open-takeover",)
        )
        assert reminder_after_first["state"] == "cancelled"
        assert reminder_after_first["due_at"] is None

        second = client.post(
            "/api/ops/conversations/open-takeover/takeover"
        )
        assert second.status_code == 200

        reminder_after_second = query_one(
            "SELECT state, due_at, reminded_at, handed_off_at "
            "FROM conversation_reminders WHERE conversation_id=?",
            ("open-takeover",)
        )
        assert dict(reminder_after_second) == dict(reminder_after_first)
        assert query_one(
            "SELECT COUNT(*) AS count FROM timeline "
            "WHERE awb=? AND event='HUMAN_TAKEOVER'",
            ("TEST-OPEN-TAKEOVER",)
        )["count"] == 1
        assert query_one(
            "SELECT status FROM conversations WHERE id=?",
            ("open-takeover",)
        )["status"] == "needs_human"


def test_takeover_on_already_needs_human_is_idempotent(
    temporary_ops_database
):
    insert_conversation(
        "already-needs-human",
        "TEST-NEEDS-HUMAN",
        "needs_human",
        outcome="not_ordered",
        reminder=("handed_off", None, 100, 110)
    )

    with TestClient(main.app) as client:
        response = client.post(
            "/api/ops/conversations/already-needs-human/takeover"
        )
        assert response.status_code == 200
        assert response.json()["status"] == "needs_human"

    reminder = query_one(
        "SELECT state, due_at, reminded_at, handed_off_at "
        "FROM conversation_reminders WHERE conversation_id=?",
        ("already-needs-human",)
    )
    assert tuple(reminder) == ("handed_off", None, 100, 110)
    assert query_one(
        "SELECT COUNT(*) AS count FROM timeline "
        "WHERE awb=? AND event='HUMAN_TAKEOVER'",
        ("TEST-NEEDS-HUMAN",)
    )["count"] == 0


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        ("resolved", "address_updated"),
        ("closed", "rto_confirmed"),
        ("opted_out", "opt_out"),
    ],
)
def test_terminal_conversation_cannot_be_taken_over(
    temporary_ops_database,
    status,
    outcome
):
    conversation_id = "terminal-" + status
    awb = "TEST-" + conversation_id.upper()
    reminder = ("cancelled", None, 100, None)
    insert_conversation(
        conversation_id,
        awb,
        status,
        outcome=outcome,
        reminder=reminder
    )

    with TestClient(main.app) as client:
        response = client.post(
            f"/api/ops/conversations/{conversation_id}/takeover"
        )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        f"Cannot take over a conversation with status '{status}'."
    )
    conversation = query_one(
        "SELECT status, outcome FROM conversations WHERE id=?",
        (conversation_id,)
    )
    assert tuple(conversation) == (status, outcome)
    assert tuple(query_one(
        "SELECT state, due_at, reminded_at, handed_off_at "
        "FROM conversation_reminders WHERE conversation_id=?",
        (conversation_id,)
    )) == reminder
    assert query_one(
        "SELECT COUNT(*) AS count FROM timeline WHERE awb=?",
        (awb,)
    )["count"] == 0


def test_takeover_status_and_timeline_roll_back_together(
    temporary_ops_database
):
    now = time.time()
    insert_conversation(
        "atomic-takeover",
        "TEST-ATOMIC-TAKEOVER",
        "open",
        reminder=("waiting_reminder", now + 3600, None, None)
    )
    connection = store.db()
    connection.execute(
        """
        CREATE TRIGGER reject_human_takeover
        BEFORE INSERT ON timeline
        WHEN NEW.event='HUMAN_TAKEOVER'
        BEGIN
            SELECT RAISE(ABORT, 'test timeline failure');
        END
        """
    )
    connection.commit()
    connection.close()

    with TestClient(main.app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/ops/conversations/atomic-takeover/takeover"
        )
    assert response.status_code == 500
    assert query_one(
        "SELECT status FROM conversations WHERE id=?",
        ("atomic-takeover",)
    )["status"] == "open"
    assert query_one(
        "SELECT state FROM conversation_reminders WHERE conversation_id=?",
        ("atomic-takeover",)
    )["state"] == "waiting_reminder"


def test_takeover_cannot_race_an_inflight_ai_tms_write(
    temporary_ops_database,
    monkeypatch,
):
    insert_conversation(
        "ai-inflight",
        "TEST-AI-INFLIGHT",
        "open",
        outcome=(
            '{"action":"reattempt","date":"2026-12-25",'
            '"slot":"morning"}'
        ),
    )

    class WriteBarrierTMS:
        def __init__(self):
            self.entered_write = asyncio.Event()
            self.release_write = asyncio.Event()

        async def write(self, awb, action, payload, key):
            self.entered_write.set()
            await self.release_write.wait()
            return {"confirmed": True}

        async def close(self):
            pass

    tms = WriteBarrierTMS()
    monkeypatch.setattr(main, "decrypt_secret", lambda value: value)
    monkeypatch.setattr(main, "client", lambda key: tms)

    async def exercise_race():
        processing = asyncio.create_task(
            main.incoming_message(
                "ai-inflight",
                main.Incoming(text="yes"),
            )
        )
        await asyncio.wait_for(tms.entered_write.wait(), timeout=3)
        with pytest.raises(HTTPException) as error:
            await dashboard.human_takeover(
                "ai-inflight",
                operator={"sub": "operator", "role": "operator"},
            )
        assert error.value.status_code == 409
        tms.release_write.set()
        return await processing

    result = asyncio.run(exercise_race())
    assert result["messages"]
    assert query_one(
        "SELECT status FROM conversations WHERE id=?",
        ("ai-inflight",),
    )["status"] == "resolved"
    assert query_one(
        "SELECT COUNT(*) AS count FROM conversation_processing_claims "
        "WHERE conversation_id=?",
        ("ai-inflight",),
    )["count"] == 0
    assert query_one(
        "SELECT COUNT(*) AS count FROM timeline "
        "WHERE awb=? AND event='REATTEMPT_SCHEDULED'",
        ("TEST-AI-INFLIGHT",),
    )["count"] == 1
    assert query_one(
        "SELECT COUNT(*) AS count FROM timeline "
        "WHERE awb=? AND event='HUMAN_TAKEOVER'",
        ("TEST-AI-INFLIGHT",),
    )["count"] == 0


def test_takeover_recovers_an_expired_ai_processing_claim(
    temporary_ops_database,
):
    insert_conversation("expired-claim", "TEST-EXPIRED-CLAIM", "open")
    connection = store.db()
    connection.execute(
        """
        INSERT INTO conversation_processing_claims
        (conversation_id, claim_token, lease_expires_at)
        VALUES (?, ?, ?)
        """,
        ("expired-claim", "crashed-worker", time.time() - 1),
    )
    connection.commit()
    connection.close()

    with TestClient(main.app) as client:
        response = client.post(
            "/api/ops/conversations/expired-claim/takeover"
        )

    assert response.status_code == 200
    assert query_one(
        "SELECT status FROM conversations WHERE id=?",
        ("expired-claim",),
    )["status"] == "needs_human"
    assert query_one(
        "SELECT COUNT(*) AS count FROM conversation_processing_claims "
        "WHERE conversation_id=?",
        ("expired-claim",),
    )["count"] == 0


def test_terminal_status_cannot_be_reopened_by_internal_transition(
    temporary_ops_database,
):
    insert_conversation(
        "internal-terminal",
        "TEST-INTERNAL-TERMINAL",
        "opted_out",
        outcome="opt_out",
    )

    with pytest.raises(ValueError, match="Invalid conversation status transition"):
        main.update_conversation("internal-terminal", status="open")

    assert tuple(query_one(
        "SELECT status, outcome FROM conversations WHERE id=?",
        ("internal-terminal",),
    )) == ("opted_out", "opt_out")


def test_return_to_ai_rejects_an_active_ai_processing_claim(
    temporary_ops_database,
):
    insert_conversation(
        "return-with-claim",
        "TEST-RETURN-CLAIM",
        "needs_human",
    )
    connection = store.db()
    connection.execute(
        """
        INSERT INTO conversation_processing_claims
        (conversation_id, claim_token, lease_expires_at)
        VALUES (?, ?, ?)
        """,
        ("return-with-claim", "active-worker", time.time() + 60),
    )
    connection.commit()
    connection.close()

    with TestClient(main.app) as client:
        response = client.post(
            "/api/ops/conversations/return-with-claim/return-to-ai"
        )

    assert response.status_code == 409
    assert query_one(
        "SELECT status FROM conversations WHERE id=?",
        ("return-with-claim",),
    )["status"] == "needs_human"
    assert query_one(
        "SELECT COUNT(*) AS count FROM timeline "
        "WHERE awb=? AND event='RETURN_TO_AI'",
        ("TEST-RETURN-CLAIM",),
    )["count"] == 0


def test_return_to_ai_is_a_single_explicit_transition(
    temporary_ops_database,
):
    insert_conversation(
        "return-once",
        "TEST-RETURN-ONCE",
        "needs_human",
    )

    with TestClient(main.app) as client:
        first = client.post(
            "/api/ops/conversations/return-once/return-to-ai"
        )
        second = client.post(
            "/api/ops/conversations/return-once/return-to-ai"
        )

    assert first.status_code == 200
    assert first.json()["status"] == "open"
    assert second.status_code == 409
    assert query_one(
        "SELECT COUNT(*) AS count FROM timeline "
        "WHERE awb=? AND event='RETURN_TO_AI'",
        ("TEST-RETURN-ONCE",),
    )["count"] == 1


def test_simultaneous_start_requests_create_one_active_conversation(
    temporary_ops_database,
    monkeypatch
):
    class StartBarrier:
        def __init__(self):
            self.count = 0
            self.lock = asyncio.Lock()
            self.both_started = asyncio.Event()

        async def wait_for_both(self):
            async with self.lock:
                self.count += 1
                if self.count == 2:
                    self.both_started.set()
            await self.both_started.wait()

    barrier = StartBarrier()
    tms_calls = {"shipment": 0, "ndr": 0}

    class FakeTMS:
        async def shipment(self, awb):
            tms_calls["shipment"] += 1
            await barrier.wait_for_both()
            return {
                "status": "NDR",
                "customer": {
                    "name": "Temporary Customer",
                    "preferred_language": "en"
                }
            }

        async def request(self, method, path, params=None):
            tms_calls["ndr"] += 1
            return {
                "data": [{
                    "awb": params["awb"],
                    "status": "open",
                    "reason_code": "TEST_REASON"
                }]
            }

        async def close(self):
            pass

    monkeypatch.setattr(main, "client", lambda key: FakeTMS())

    async def start_twice():
        return await asyncio.gather(
            main.start_conversation(
                main.Start(awb="TEST-AWB-RACE", tms_api_key="test-key")
            ),
            main.start_conversation(
                main.Start(awb="TEST-AWB-RACE", tms_api_key="test-key")
            )
        )

    results = asyncio.run(start_twice())
    conversation_ids = {
        result["conversation_id"] for result in results
    }
    assert len(conversation_ids) == 1
    assert tms_calls == {"shipment": 2, "ndr": 2}

    connection = store.db()
    try:
        assert connection.execute(
            "SELECT COUNT(*) FROM conversations WHERE awb=? "
            "AND status IN ('open', 'needs_human')",
            ("TEST-AWB-RACE",)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM messages WHERE conversation_id=?",
            (next(iter(conversation_ids)),)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM conversation_reminders "
            "WHERE conversation_id=?",
            (next(iter(conversation_ids)),)
        ).fetchone()[0] == 1
    finally:
        connection.close()


def test_existing_active_duplicates_are_reused_without_modification(
    temporary_ops_database,
    monkeypatch
):
    insert_conversation(
        "duplicate-older",
        "TEST-AWB-EXISTING-DUPLICATES",
        "open",
        outcome='{"action": "address_collect"}',
        created_at="2026-12-23 12:00:00"
    )
    insert_conversation(
        "duplicate-newer",
        "TEST-AWB-EXISTING-DUPLICATES",
        "open",
        outcome='{"action": "prepaid"}',
        created_at="2026-12-23 12:01:00"
    )
    connection = store.db()
    for conversation_id, text in (
        ("duplicate-older", "older customer history"),
        ("duplicate-newer", "newer customer history"),
    ):
        connection.execute(
            "INSERT INTO messages (conversation_id, role, text) "
            "VALUES (?, 'customer', ?)",
            (conversation_id, text)
        )
    connection.commit()
    connection.close()

    monkeypatch.setattr(
        main,
        "client",
        lambda key: pytest.fail("TMS should not be called for an active AWB")
    )
    result = asyncio.run(
        main.start_conversation(
            main.Start(
                awb="TEST-AWB-EXISTING-DUPLICATES",
                tms_api_key="test-key"
            )
        )
    )

    assert result == {
        "conversation_id": "duplicate-newer",
        "messages": []
    }
    connection = store.db()
    try:
        conversations = connection.execute(
            "SELECT id, status, outcome FROM conversations "
            "WHERE awb=? ORDER BY created_at",
            ("TEST-AWB-EXISTING-DUPLICATES",)
        ).fetchall()
        assert [tuple(row) for row in conversations] == [
            (
                "duplicate-older",
                "open",
                '{"action": "address_collect"}'
            ),
            (
                "duplicate-newer",
                "open",
                '{"action": "prepaid"}'
            ),
        ]
        messages = connection.execute(
            "SELECT conversation_id, text FROM messages "
            "WHERE conversation_id IN (?, ?) ORDER BY id",
            ("duplicate-older", "duplicate-newer")
        ).fetchall()
        assert [tuple(row) for row in messages] == [
            ("duplicate-older", "older customer history"),
            ("duplicate-newer", "newer customer history"),
        ]
    finally:
        connection.close()

def test_new_conversation_saves_encrypted_whatsapp_contact_mapping(
    temporary_ops_database,
    monkeypatch
):
    monkeypatch.setattr(
        security,
        "WHATSAPP_PHONE_HASH_SECRET",
        "test-whatsapp-hash-secret-at-least-32-chars"
    )

    customer_phone = "919876543210"

    class FakeTMS:
        async def shipment(self, awb):
            return {
                "status": "NDR",
                "customer": {
                    "name": "Test Customer",
                    "phone": customer_phone,
                    "preferred_language": "en"
                }
            }

        async def request(self, method, path, params=None):
            return {
                "data": [{
                    "awb": params["awb"],
                    "status": "open",
                    "reason_code": "TEST_REASON"
                }]
            }

        async def close(self):
            pass

    monkeypatch.setattr(main, "client", lambda key: FakeTMS())

    result = asyncio.run(
        main.start_conversation(
            main.Start(
                awb="TEST-WHATSAPP-MAPPING",
                tms_api_key="test-key"
            )
        )
    )

    conversation_id = result["conversation_id"]
    expected_hash = security.whatsapp_phone_hash(customer_phone)

    connection = store.db()
    try:
        row = connection.execute(
            """
            SELECT conversation_id, wa_id_hash, phone_encrypted
            FROM whatsapp_contacts
            WHERE conversation_id=?
            """,
            (conversation_id,)
        ).fetchone()

        assert row is not None
        assert row["conversation_id"] == conversation_id
        assert row["wa_id_hash"] == expected_hash
        assert row["phone_encrypted"] != customer_phone
        assert security.decrypt_address(row["phone_encrypted"]) == customer_phone

        active_contact = store.find_active_whatsapp_contact(expected_hash)
        assert active_contact is not None
        assert active_contact["conversation_id"] == conversation_id
        assert active_contact["phone"] == customer_phone
    finally:
        connection.close()


def test_new_conversation_without_customer_phone_still_succeeds(
    temporary_ops_database,
    monkeypatch
):
    monkeypatch.setattr(
        security,
        "WHATSAPP_PHONE_HASH_SECRET",
        "test-whatsapp-hash-secret-at-least-32-chars"
    )

    class FakeTMS:
        async def shipment(self, awb):
            return {
                "status": "NDR",
                "customer": {
                    "name": "Test Customer",
                    "preferred_language": "en"
                }
            }

        async def request(self, method, path, params=None):
            return {
                "data": [{
                    "awb": params["awb"],
                    "status": "open",
                    "reason_code": "TEST_REASON"
                }]
            }

        async def close(self):
            pass

    monkeypatch.setattr(main, "client", lambda key: FakeTMS())

    result = asyncio.run(
        main.start_conversation(
            main.Start(
                awb="TEST-WHATSAPP-NO-PHONE",
                tms_api_key="test-key"
            )
        )
    )

    assert result["conversation_id"]

    connection = store.db()
    try:
        row = connection.execute(
            """
            SELECT COUNT(*) AS total
            FROM whatsapp_contacts
            WHERE conversation_id=?
            """,
            (result["conversation_id"],)
        ).fetchone()

        assert row["total"] == 0

        conversation = connection.execute(
            "SELECT status FROM conversations WHERE id=?",
            (result["conversation_id"],)
        ).fetchone()

        assert conversation["status"] == "open"
    finally:
        connection.close()
