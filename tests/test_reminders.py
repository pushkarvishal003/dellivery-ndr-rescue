import pytest
import asyncio
import httpx
import time
from fastapi import HTTPException

from app import main, reminders, store
from app import dashboard


@pytest.fixture
def reminder_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATABASE_PATH", str(tmp_path / "reminders.db"))
    monkeypatch.setattr(reminders, "REMINDER_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "mock")
    monkeypatch.setattr(reminders, "ENVIRONMENT", "test")

    c = store.db()
    c.execute(
        """
        INSERT INTO conversations
        (id, awb, api_key, status, language, outcome, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("reminder-test", "AWB-REMINDER-TEST", "test-key", "open", "en", None, "2026-01-01")
    )
    reminders.create_initial_reminder(c, "reminder-test", now=100)
    c.commit()
    c.close()
    return "reminder-test"


def fetch_one(sql, parameters=()):
    c = store.db()
    try:
        return c.execute(sql, parameters).fetchone()
    finally:
        c.close()


class ConfirmedDeliveryProvider:
    async def send(self, conversation_id, awb, text, idempotency_key=None):
        return {
            "status": "delivered",
            "provider_reference": "provider-confirmed-reference",
        }


def add_conversation(c, conversation_id, awb, language="en", outcome=None):
    c.execute(
        """
        INSERT INTO conversations
        (id, awb, api_key, status, language, outcome, created_at)
        VALUES (?, ?, 'synthetic', 'open', ?, ?, '2026-01-01T00:00:00Z')
        """,
        (conversation_id, awb, language, outcome),
    )
    reminders.create_initial_reminder(c, conversation_id, now=100)


def test_due_reminder_and_handoff_are_exactly_once(reminder_db, monkeypatch):
    conversation_id = reminder_db

    prepared = reminders.process_due_reminders(now=110)
    assert prepared == {"reminders_prepared": 1, "handed_off": 0}
    assert reminders.process_due_reminders(now=110) == {
        "reminders_prepared": 0,
        "handed_off": 0,
    }

    monkeypatch.setattr(
        reminders, "get_reminder_provider", lambda: ConfirmedDeliveryProvider()
    )
    asyncio.run(reminders.deliver_pending_reminders())
    connection = store.db()
    connection.execute(
        "UPDATE conversation_reminders SET due_at=120 WHERE conversation_id=?",
        (conversation_id,),
    )
    connection.commit()
    connection.close()

    handed_off = reminders.process_due_reminders(now=120)
    assert handed_off == {"reminders_prepared": 0, "handed_off": 1}
    assert reminders.process_due_reminders(now=120) == {
        "reminders_prepared": 0,
        "handed_off": 0,
    }

    conversation = fetch_one(
        "SELECT status FROM conversations WHERE id=?",
        (conversation_id,)
    )
    assert conversation["status"] == "needs_human"

    state = fetch_one(
        "SELECT state FROM conversation_reminders WHERE conversation_id=?",
        (conversation_id,)
    )
    assert state["state"] == "handed_off"

    events = fetch_one(
        """
        SELECT
            SUM(CASE WHEN event='REMINDER_PREPARED' THEN 1 ELSE 0 END) AS reminders,
            SUM(CASE WHEN event='REMINDER_HANDOFF' THEN 1 ELSE 0 END) AS handoffs
        FROM timeline WHERE awb=?
        """,
        ("AWB-REMINDER-TEST",)
    )
    assert events["reminders"] == 1
    assert events["handoffs"] == 1
    prepared_event = fetch_one(
        "SELECT detail FROM timeline WHERE awb=? AND event='REMINDER_PREPARED'",
        ("AWB-REMINDER-TEST",)
    )
    assert "waiting for provider confirmation" in prepared_event["detail"]


def test_reminder_state_survives_worker_restart(reminder_db, monkeypatch):
    conversation_id = reminder_db

    reminders.process_due_reminders(now=110)
    monkeypatch.setattr(
        reminders, "get_reminder_provider", lambda: ConfirmedDeliveryProvider()
    )
    asyncio.run(reminders.deliver_pending_reminders())
    connection = store.db()
    connection.execute(
        "UPDATE conversation_reminders SET due_at=120 WHERE conversation_id=?",
        (conversation_id,),
    )
    connection.commit()
    connection.close()

    reminders.initialize_reminders(now=115)
    assert reminders.process_due_reminders(now=119) == {
        "reminders_prepared": 0,
        "handed_off": 0,
    }
    assert reminders.process_due_reminders(now=120) == {
        "reminders_prepared": 0,
        "handed_off": 1,
    }
    assert fetch_one(
        "SELECT state FROM conversation_reminders WHERE conversation_id=?",
        (conversation_id,)
    )["state"] == "handed_off"


def test_customer_reply_before_timeout_cancels_reminder(reminder_db):
    conversation_id = reminder_db

    assert reminders.record_customer_activity(conversation_id, now=105)
    assert reminders.process_due_reminders(now=110) == {
        "reminders_prepared": 0,
        "handed_off": 0,
    }
    assert fetch_one(
        "SELECT state, due_at FROM conversation_reminders WHERE conversation_id=?",
        (conversation_id,)
    )[:] == ("replied", None)


def test_reply_after_reminder_prevents_ops_handoff(reminder_db):
    conversation_id = reminder_db

    reminders.process_due_reminders(now=110)
    assert reminders.record_customer_activity(conversation_id, now=111)
    assert reminders.process_due_reminders(now=1000) == {
        "reminders_prepared": 0,
        "handed_off": 0,
    }
    assert fetch_one(
        "SELECT status FROM conversations WHERE id=?",
        (conversation_id,)
    )["status"] == "open"


@pytest.mark.parametrize(
    "status",
    ["opted_out", "closed", "resolved", "needs_human"],
)
def test_ineligible_conversations_do_not_receive_reminders(reminder_db, status):
    conversation_id = reminder_db

    main.update_conversation(
        conversation_id,
        status=status,
        outcome=status
    )

    assert reminders.process_due_reminders(now=110) == {
        "reminders_prepared": 0,
        "handed_off": 0,
    }
    assert fetch_one(
        "SELECT state FROM conversation_reminders WHERE conversation_id=?",
        (conversation_id,)
    )["state"] == "cancelled"
    assert fetch_one(
        "SELECT COUNT(*) AS count FROM timeline "
        "WHERE awb=? AND event='REMINDER_PREPARED'",
        ("AWB-REMINDER-TEST",)
    )["count"] == 0


def test_webhook_provider_passes_idempotency_key_in_header_and_payload(monkeypatch):
    captured = {}

    def handler(request):
        captured["header"] = request.headers.get("Idempotency-Key")
        captured["payload"] = __import__("json").loads(request.content)
        return httpx.Response(
            200,
            json={
                "status": "delivered",
                "provider_reference": "PROVIDER-001",
                "id": "provider-id-001",
            },
            request=request,
        )

    async def run():
        provider = reminders.WebhookReminderProvider("https://provider.test/send")
        import app.reminders as reminder_module
        monkeypatch.setattr(reminder_module, "REMINDER_PROVIDER_API_KEY", "")

        import httpx
        transport = httpx.MockTransport(handler)
        original_async_client = httpx.AsyncClient

        class CapturingClient:
            def __init__(self, *args, **kwargs):
                self.client = original_async_client(
                    transport=transport,
                    timeout=10,
                )
            async def __aenter__(self):
                await self.client.__aenter__()
                return self.client
            async def __aexit__(self, *args):
                await self.client.__aexit__(*args)

        monkeypatch.setattr(httpx, "AsyncClient", CapturingClient)
        result = await provider.send(
            "conversation-1",
            "AWB-1",
            "Reminder",
            idempotency_key="reminder:test-key",
        )
        return result

    result = asyncio.run(run())
    assert result["status"] == "delivered"
    assert result["provider_reference"] == "PROVIDER-001"
    assert captured["header"] == "reminder:test-key"
    assert captured["payload"]["idempotency_key"] == "reminder:test-key"


def test_mock_provider_duplicate_request_returns_same_result():
    provider = reminders.MockReminderProvider()

    async def run():
        first = await provider.send(
            "conversation-1",
            "AWB-1",
            "Reminder",
            idempotency_key="reminder:test-key",
        )
        second = await provider.send(
            "conversation-1",
            "AWB-1",
            "Reminder",
            idempotency_key="reminder:test-key",
        )
        return first, second

    first, second = asyncio.run(run())
    assert first == second


def test_process_restart_reclassifies_sending_as_uncertain(reminder_db):
    c = store.db()
    c.execute(
        "INSERT OR REPLACE INTO reminder_deliveries "
        "(conversation_id,provider,status,attempts,idempotency_key,"
        "error_category,created_at,updated_at) "
        "VALUES (?, 'mock', 'sending', 1, 'reminder:test', NULL, ?, ?)",
        ("reminder-test", "2026-01-01", "2026-01-01"),
    )
    c.commit()
    c.close()

    reminders.initialize_reminders(now=100)

    row = fetch_one(
        "SELECT status, error_category "
        "FROM reminder_deliveries WHERE conversation_id=?",
        ("reminder-test",),
    )
    assert row["status"] == "uncertain"
    assert row["error_category"] == "process_restart_before_confirmation"


def test_process_restart_requeues_stuck_sending_only_with_idempotency(
    reminder_db, monkeypatch
):
    c = store.db()
    c.execute(
        """
        INSERT OR REPLACE INTO reminder_deliveries
        (conversation_id, provider, status, attempts, idempotency_key,
         created_at, updated_at)
        VALUES (?, 'webhook', 'sending', 1, 'reminder:stable-key', ?, ?)
        """,
        (reminder_db, "2026-01-01", "2026-01-01"),
    )
    c.commit()
    c.close()
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "webhook")
    monkeypatch.setattr(
        reminders,
        "REMINDER_PROVIDER_WEBHOOK_URL",
        "https://provider.test/send",
    )
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_IDEMPOTENT", True)

    reminders.initialize_reminders(now=120)

    row = fetch_one(
        "SELECT status, attempts, idempotency_key, next_attempt_at "
        "FROM reminder_deliveries WHERE conversation_id=?",
        (reminder_db,),
    )
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    assert row["idempotency_key"] == "reminder:stable-key"
    assert row["next_attempt_at"] == 120


def test_uncertain_sending_record_is_not_blindly_resend(reminder_db):
    c = store.db()
    c.execute(
        "INSERT OR REPLACE INTO reminder_deliveries "
        "(conversation_id,provider,status,attempts,idempotency_key,"
        "error_category,created_at,updated_at) "
        "VALUES (?, 'mock', 'uncertain', 1, 'reminder:test', "
        "'provider_timeout', ?, ?)",
        ("reminder-test", "2026-01-01", "2026-01-01"),
    )
    c.execute(
        "UPDATE conversation_reminders "
        "SET state='waiting_reply', due_at=NULL "
        "WHERE conversation_id=?",
        ("reminder-test",),
    )
    c.commit()
    c.close()

    async def call():
        await reminders.deliver_pending_reminders()

    asyncio.run(call())

    row = fetch_one(
        "SELECT status, attempts "
        "FROM reminder_deliveries WHERE conversation_id=?",
        ("reminder-test",),
    )
    assert row["status"] == "uncertain"
    assert row["attempts"] == 1


@pytest.mark.parametrize(
    "error_type, expected_category",
    [
        (httpx.ConnectError, "provider_network_outcome_unknown"),
        (httpx.ReadError, "provider_network_outcome_unknown"),
        (httpx.RemoteProtocolError, "provider_network_outcome_unknown"),
        (httpx.ReadTimeout, "provider_timeout"),
    ],
)
def test_transport_failures_mark_delivery_uncertain(
    reminder_db, monkeypatch, error_type, expected_category
):
    assert reminders.process_due_reminders(now=110) == {
        "reminders_prepared": 1,
        "handed_off": 0,
    }
    calls = []

    def handler(request):
        calls.append(request)
        raise error_type("connection lost", request=request)

    original_async_client = httpx.AsyncClient

    class MockTransportClient:
        def __init__(self, *args, **kwargs):
            self.client = original_async_client(
                transport=httpx.MockTransport(handler),
                timeout=kwargs.get("timeout"),
            )

        async def __aenter__(self):
            await self.client.__aenter__()
            return self.client

        async def __aexit__(self, *args):
            await self.client.__aexit__(*args)

    monkeypatch.setattr(httpx, "AsyncClient", MockTransportClient)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_API_KEY", "")
    monkeypatch.setattr(
        reminders,
        "get_reminder_provider",
        lambda: reminders.WebhookReminderProvider("https://provider.test/send"),
    )

    async def call():
        await reminders.deliver_pending_reminders()

    asyncio.run(call())

    row = fetch_one(
        "SELECT status, attempts, provider_reference, idempotency_key, error_category "
        "FROM reminder_deliveries WHERE conversation_id=?",
        (reminder_db,),
    )
    assert row["status"] == "uncertain"
    assert row["attempts"] == 1
    assert row["provider_reference"] is None
    assert row["idempotency_key"].startswith("reminder:")
    assert row["error_category"] == expected_category

    asyncio.run(call())
    assert len(calls) == 1


@pytest.mark.parametrize(
    "status_code, expected_status, expected_category, expected_calls",
    [
        (500, "uncertain", "provider_5xx", 1),
        (502, "uncertain", "provider_5xx", 1),
        (503, "uncertain", "provider_5xx", 1),
        (429, "pending", "rate_limited", 1),
    ],
)
def test_http_provider_failures_have_safe_retry_state(
    reminder_db,
    monkeypatch,
    status_code,
    expected_status,
    expected_category,
    expected_calls,
):
    assert reminders.process_due_reminders(now=110) == {
        "reminders_prepared": 1,
        "handed_off": 0,
    }
    calls = []

    def handler(request):
        calls.append(request)
        headers = {"Retry-After": "120"} if status_code == 429 else None
        return httpx.Response(status_code, headers=headers, request=request)

    original_async_client = httpx.AsyncClient

    class MockTransportClient:
        def __init__(self, *args, **kwargs):
            self.client = original_async_client(
                transport=httpx.MockTransport(handler),
                timeout=kwargs.get("timeout"),
            )

        async def __aenter__(self):
            await self.client.__aenter__()
            return self.client

        async def __aexit__(self, *args):
            await self.client.__aexit__(*args)

    monkeypatch.setattr(httpx, "AsyncClient", MockTransportClient)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_API_KEY", "")
    monkeypatch.setattr(
        reminders,
        "get_reminder_provider",
        lambda: reminders.WebhookReminderProvider("https://provider.test/send"),
    )

    async def call():
        await reminders.deliver_pending_reminders()

    asyncio.run(call())
    row = fetch_one(
        "SELECT status, attempts, provider_reference, idempotency_key, "
        "error_category, next_attempt_at "
        "FROM reminder_deliveries WHERE conversation_id=?",
        (reminder_db,),
    )
    assert row["status"] == expected_status
    assert row["attempts"] == 1
    assert row["provider_reference"] is None
    assert row["idempotency_key"].startswith("reminder:")
    assert row["error_category"] == expected_category
    if status_code == 429:
        assert row["next_attempt_at"] >= time.time() + 119

    asyncio.run(call())
    assert len(calls) == expected_calls


def test_restart_backfill_skips_conversations_with_customer_replies(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(store, "DATABASE_PATH", str(tmp_path / "backfill.db"))
    c = store.db()
    add_conversation(c, "already-replied", "AWB-REPLIED")
    c.execute(
        """
        INSERT INTO messages (conversation_id, role, text, created_at)
        VALUES ('already-replied', 'customer', 'synthetic reply', ?)
        """,
        ("2026-01-01T00:01:00Z",),
    )
    c.execute(
        """
        INSERT INTO conversations
        (id, awb, api_key, status, language, outcome, created_at)
        VALUES ('legacy-replied', 'AWB-LEGACY-REPLIED', 'synthetic',
                'open', 'en', NULL, '2026-01-01T00:00:00Z')
        """
    )
    c.execute(
        """
        INSERT INTO messages (conversation_id, role, text, created_at)
        VALUES ('legacy-replied', 'customer', 'synthetic reply', ?)
        """,
        ("2026-01-01T00:01:00Z",),
    )
    c.commit()
    c.close()

    reminders.initialize_reminders(now=100)

    assert fetch_one(
        "SELECT state FROM conversation_reminders WHERE conversation_id=?",
        ("already-replied",),
    )["state"] == "waiting_reminder"
    assert fetch_one(
        "SELECT COUNT(*) AS count FROM conversation_reminders "
        "WHERE conversation_id='legacy-replied'"
    )["count"] == 0


def test_customer_reply_cancels_pending_delivery_before_provider_call(
    reminder_db, monkeypatch
):
    reminders.process_due_reminders(now=110)
    assert reminders.record_customer_activity(reminder_db, now=111)

    class CountingProvider:
        calls = 0

        async def send(self, *args, **kwargs):
            self.calls += 1
            return {"status": "delivered", "provider_reference": "unexpected"}

    provider = CountingProvider()
    monkeypatch.setattr(reminders, "get_reminder_provider", lambda: provider)
    asyncio.run(reminders.deliver_pending_reminders())

    delivery = fetch_one(
        "SELECT status, attempts FROM reminder_deliveries WHERE conversation_id=?",
        (reminder_db,),
    )
    assert provider.calls == 0
    assert tuple(delivery) == ("cancelled", 0)


def test_no_provider_is_not_sent_and_does_not_start_handoff_timer(
    reminder_db, monkeypatch
):
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "")
    reminders.process_due_reminders(now=110)
    asyncio.run(reminders.deliver_pending_reminders())

    delivery = fetch_one(
        "SELECT status, attempts, delivered_at FROM reminder_deliveries "
        "WHERE conversation_id=?",
        (reminder_db,),
    )
    assert tuple(delivery) == ("not_configured", 0, None)
    assert reminders.process_due_reminders(now=10000) == {
        "reminders_prepared": 0,
        "handed_off": 0,
    }
    assert fetch_one(
        "SELECT status FROM conversations WHERE id=?",
        (reminder_db,),
    )["status"] == "open"


def test_reminded_conversation_is_not_rescheduled_after_return_to_ai(
    reminder_db, monkeypatch
):
    reminders.process_due_reminders(now=110)
    main.update_conversation(reminder_db, status="needs_human")
    result = asyncio.run(
        dashboard.return_conversation_to_ai(
            reminder_db,
            operator={"sub": "synthetic-operator", "role": "admin"},
        )
    )

    assert result["status"] == "open"
    state = fetch_one(
        "SELECT state, reminded_at FROM conversation_reminders "
        "WHERE conversation_id=?",
        (reminder_db,),
    )
    assert state["state"] == "waiting_reminder"
    assert state["reminded_at"] is None
    assert reminders.process_due_reminders(now=10000)["reminders_prepared"] == 0


def test_due_reminder_processing_is_batched(reminder_db, monkeypatch):
    monkeypatch.setattr(reminders, "REMINDER_BATCH_SIZE", 2)
    c = store.db()
    for index in range(4):
        add_conversation(c, f"batch-{index}", f"AWB-BATCH-{index}")
    c.commit()
    c.close()

    result = reminders.process_due_reminders(now=110)
    assert result["reminders_prepared"] == 2
    assert fetch_one(
        "SELECT COUNT(*) AS count FROM conversation_reminders "
        "WHERE state='waiting_reply'"
    )["count"] == 2
    assert fetch_one(
        "SELECT COUNT(*) AS count FROM conversation_reminders "
        "WHERE state='waiting_reminder'"
    )["count"] == 3


@pytest.mark.parametrize(
    "language, expected",
    [
        ("en", "reply to this message"),
        ("hi", "नमस्ते"),
        ("hinglish", "Hi"),
        ("ta", "வணக்கம்"),
    ],
)
def test_reminder_message_is_localized_and_contextual(
    language, expected, monkeypatch
):
    monkeypatch.setattr(
        reminders,
        "get_brand_config",
        lambda: {"tone": "friendly", "supported_languages": ["en", "hi", "hinglish", "ta"]},
    )
    message = reminders.build_reminder_text(
        language,
        "AWB-123456",
        "recipient_unavailable",
    )
    assert expected in message
    assert "3456" in message
    reason_expected = {
        "en": "recipient unavailable",
        "hi": "प्राप्तकर्ता",
        "hinglish": "recipient available nahi the",
        "ta": "பெறுநர்",
    }
    assert reason_expected[language].lower() in message.lower()
    assert not any(term in message.lower() for term in ("refund", "discount", "guaranteed"))


def test_reminder_message_masks_pii_and_address_reasons():
    message = reminders.build_reminder_text(
        "en",
        "AWB-123456",
        "Address at 123 Main Road, call 9876543210",
    )
    assert "9876543210" not in message
    assert "123 Main Road" not in message
    assert "delivery attempt was unsuccessful" in message


def test_mock_provider_is_disabled_in_production(monkeypatch):
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "mock")
    monkeypatch.setattr(reminders, "ENVIRONMENT", "production")
    assert isinstance(reminders.get_reminder_provider(), reminders.PendingProvider)


def test_uncertain_delivery_retries_only_with_explicit_provider_idempotency(
    reminder_db, monkeypatch
):
    reminders.process_due_reminders(now=110)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_IDEMPOTENT", True)

    class IdempotentProvider:
        def __init__(self):
            self.keys = []

        async def send(self, _conversation_id, _awb, _text, idempotency_key=None):
            self.keys.append(idempotency_key)
            if len(self.keys) == 1:
                return {"status": "uncertain", "error_category": "lost_response"}
            return {
                "status": "delivered",
                "provider_reference": "actual-provider-ref",
            }

    provider = IdempotentProvider()
    monkeypatch.setattr(reminders, "get_reminder_provider", lambda: provider)
    asyncio.run(reminders.deliver_pending_reminders())
    row = fetch_one(
        "SELECT status, attempts, idempotency_key "
        "FROM reminder_deliveries WHERE conversation_id=?",
        (reminder_db,),
    )
    assert tuple(row[:2]) == ("pending", 1)
    c = store.db()
    c.execute(
        "UPDATE reminder_deliveries SET next_attempt_at=0 WHERE conversation_id=?",
        (reminder_db,),
    )
    c.commit()
    c.close()

    asyncio.run(reminders.deliver_pending_reminders())
    row = fetch_one(
        "SELECT status, attempts, provider_reference, idempotency_key "
        "FROM reminder_deliveries WHERE conversation_id=?",
        (reminder_db,),
    )
    assert row["status"] == "delivered"
    assert row["attempts"] == 2
    assert row["provider_reference"] == "actual-provider-ref"
    assert row["idempotency_key"] == provider.keys[0] == provider.keys[1]


def test_unexpected_provider_exception_is_persisted_as_uncertain(
    reminder_db, monkeypatch
):
    reminders.process_due_reminders(now=110)

    class BrokenProvider:
        async def send(self, *args, **kwargs):
            raise RuntimeError("secret-bearing exception text must not be logged")

    monkeypatch.setattr(reminders, "get_reminder_provider", lambda: BrokenProvider())
    asyncio.run(reminders.deliver_pending_reminders())
    row = fetch_one(
        "SELECT status, error_category FROM reminder_deliveries "
        "WHERE conversation_id=?",
        (reminder_db,),
    )
    assert tuple(row) == ("uncertain", "provider_exception")


def test_reminder_ops_api_exposes_safe_metrics_and_history(
    reminder_db, monkeypatch
):
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "")
    reminders.process_due_reminders(now=110)
    result = asyncio.run(
        dashboard.ops_reminders(
            operator={"sub": "synthetic-operator", "role": "admin"}
        )
    )
    assert result["counts"]["prepared"] == 1
    assert result["counts"]["not_configured"] == 1
    assert result["provider"] == "not_configured"
    assert result["history"][0]["conversation_id"] == reminder_db
    assert "idempotency_key" not in result["history"][0]
    assert 'id="reminderAutomation"' in dashboard.DASHBOARD_HTML
    assert "Refresh Reminder Status" in dashboard.DASHBOARD_HTML


def test_operator_retry_requires_confirmed_provider_idempotency(
    reminder_db, monkeypatch
):
    reminders.process_due_reminders(now=110)
    c = store.db()
    c.execute(
        """
        UPDATE reminder_deliveries
        SET status='uncertain', attempts=1, idempotency_key='reminder:stable-key'
        WHERE conversation_id=?
        """,
        (reminder_db,),
    )
    c.commit()
    c.close()
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "webhook")
    monkeypatch.setattr(
        reminders,
        "REMINDER_PROVIDER_WEBHOOK_URL",
        "https://provider.test/send",
    )
    monkeypatch.setattr(dashboard, "REMINDER_PROVIDER_IDEMPOTENT", False)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_IDEMPOTENT", False)
    operator = {"sub": "synthetic-operator", "role": "admin"}

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(dashboard.ops_retry_reminder(reminder_db, operator=operator))
    assert exc_info.value.status_code == 409
    assert fetch_one(
        "SELECT status FROM reminder_deliveries WHERE conversation_id=?",
        (reminder_db,),
    )["status"] == "uncertain"

    monkeypatch.setattr(dashboard, "REMINDER_PROVIDER_IDEMPOTENT", True)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_IDEMPOTENT", True)
    history = asyncio.run(dashboard.ops_reminders(operator=operator))
    assert history["history"][0]["can_retry"] is True
    result = asyncio.run(
        dashboard.ops_retry_reminder(reminder_db, operator=operator)
    )
    assert result["retry_queued"] is True
    delivery = fetch_one(
        "SELECT status, attempts, idempotency_key "
        "FROM reminder_deliveries WHERE conversation_id=?",
        (reminder_db,),
    )
    assert tuple(delivery) == ("pending", 1, "reminder:stable-key")
    assert "Safe retry (idempotent)" in dashboard.DASHBOARD_HTML


@pytest.mark.parametrize(
    "status_code, expected_status",
    [(400, "failed"), (401, "failed"), (403, "failed")],
)
def test_webhook_provider_permanent_4xx_failure_is_not_retried(
    reminder_db, monkeypatch, status_code, expected_status
):
    reminders.process_due_reminders(now=110)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status_code, request=request)

    original_async_client = httpx.AsyncClient

    class MockTransportClient:
        def __init__(self, *args, **kwargs):
            self.client = original_async_client(
                transport=httpx.MockTransport(handler),
                timeout=kwargs.get("timeout"),
            )

        async def __aenter__(self):
            await self.client.__aenter__()
            return self.client

        async def __aexit__(self, *args):
            await self.client.__aexit__(*args)

    monkeypatch.setattr(httpx, "AsyncClient", MockTransportClient)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_API_KEY", "")
    provider = reminders.WebhookReminderProvider("https://provider.test/send")
    monkeypatch.setattr(reminders, "get_reminder_provider", lambda: provider)

    asyncio.run(reminders.deliver_pending_reminders())
    row = fetch_one(
        "SELECT status, error_category, attempts FROM reminder_deliveries "
        "WHERE conversation_id=?",
        (reminder_db,),
    )
    assert row["status"] == expected_status
    assert row["error_category"] == f"provider_http_{status_code}"
    assert row["attempts"] == 1
    asyncio.run(reminders.deliver_pending_reminders())
    assert len(calls) == 1
