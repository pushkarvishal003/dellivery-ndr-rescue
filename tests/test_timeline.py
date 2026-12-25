import asyncio
import json
import sqlite3

import httpx
import pytest
from fastapi import HTTPException

from app import dashboard, main, store


@pytest.fixture
def timeline_conversation(tmp_path, monkeypatch):
    monkeypatch.setattr(
        store,
        "DATABASE_PATH",
        str(tmp_path / "timeline-test.db"),
    )
    monkeypatch.setattr(dashboard, "TMS_API_KEY", "fake-tms-key")
    connection = store.db()
    connection.execute(
        """
        INSERT INTO conversations
        (id, awb, api_key, status, language, outcome, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "timeline-conversation",
            "AWB-TIMELINE-TEST",
            "not-a-real-key",
            "open",
            "en",
            None,
            "2026-01-01T00:00:00+00:00",
        ),
    )
    connection.commit()
    connection.close()
    return "timeline-conversation", "AWB-TIMELINE-TEST"


class FakeTMS:
    def __init__(self, response=None, error=None):
        self.response = response or {}
        self.error = error
        self.requested_awbs = []
        self.closed = False

    async def shipment(self, awb):
        self.requested_awbs.append(awb)
        if self.error:
            raise self.error
        return self.response

    async def close(self):
        self.closed = True


def _call_timeline(conversation_id):
    return asyncio.run(
        dashboard.ops_shipment_timeline(
            conversation_id,
            operator={"sub": "test-operator", "role": "admin"},
        )
    )


def test_tms_timeline_success_uses_actual_response_fields(
    timeline_conversation, monkeypatch
):
    conversation_id, awb = timeline_conversation
    fake = FakeTMS(
        {
            "awb": awb,
            "timeline": [
                {
                    "at": "2026-01-02T00:00:00Z",
                    "event": "OUT_FOR_DELIVERY",
                    "detail": "Shipment out for delivery",
                }
            ],
        }
    )
    monkeypatch.setattr(dashboard, "TMSClient", lambda _key: fake)

    result = _call_timeline(conversation_id)

    assert result["source"] == "tms"
    assert result["warning"] is None
    assert result["timeline"] == [
        {
            "at": "2026-01-02T00:00:00Z",
            "event": "OUT_FOR_DELIVERY",
            "detail": "Shipment out for delivery",
            "source": "TMS",
        }
    ]
    assert fake.requested_awbs == [awb]
    assert fake.closed is True


def test_empty_tms_timeline_returns_consistent_empty_response(
    timeline_conversation, monkeypatch
):
    conversation_id, _ = timeline_conversation
    monkeypatch.setattr(
        dashboard,
        "TMSClient",
        lambda _key: FakeTMS({"timeline": []}),
    )

    result = _call_timeline(conversation_id)

    assert result["timeline"] == []
    assert result["source"] == "tms"
    assert result["warning"] is None


def test_invalid_awb_is_rejected_before_tms_request(
    timeline_conversation, monkeypatch
):
    conversation_id, _ = timeline_conversation
    connection = store.db()
    connection.execute(
        "UPDATE conversations SET awb=? WHERE id=?",
        ("bad awb", conversation_id),
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(
        dashboard,
        "TMSClient",
        lambda _key: pytest.fail("TMS must not receive an invalid AWB"),
    )

    with pytest.raises(HTTPException) as exc_info:
        _call_timeline(conversation_id)

    assert exc_info.value.status_code == 422


def test_tms_timeout_falls_back_to_local_timeline(
    timeline_conversation, monkeypatch
):
    conversation_id, awb = timeline_conversation
    connection = store.db()
    connection.execute(
        "INSERT INTO timeline (awb, event, detail, created_at) "
        "VALUES (?, 'HUMAN_TAKEOVER', 'Assigned for review', ?)",
        (awb, "2026-01-02T00:00:00+00:00"),
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(dashboard, "TIMELINE_TMS_TIMEOUT_SECONDS", 0.01)

    class SlowTMS(FakeTMS):
        async def shipment(self, _awb):
            await asyncio.sleep(0.05)
            return {"timeline": []}

    monkeypatch.setattr(dashboard, "TMSClient", lambda _key: SlowTMS())

    result = _call_timeline(conversation_id)

    assert result["source"] == "local"
    assert "timed out" in result["warning"]
    assert result["timeline"][0]["event"] == "HUMAN_TAKEOVER"
    assert result["timeline"][0]["source"] == "LOCAL"


@pytest.mark.parametrize(
    "status_code, expected_warning",
    [
        (429, "rate limited (HTTP 429)"),
        (500, "service error (HTTP 500)"),
        (502, "service error (HTTP 502)"),
        (503, "service error (HTTP 503)"),
    ],
)
def test_tms_http_failures_fall_back_to_local_events(
    timeline_conversation, monkeypatch, status_code, expected_warning
):
    conversation_id, awb = timeline_conversation
    connection = store.db()
    connection.execute(
        "INSERT INTO timeline (awb, event, detail, created_at) "
        "VALUES (?, 'LOCAL_EVENT', 'Local event', ?)",
        (awb, "2026-01-02T00:00:00+00:00"),
    )
    connection.commit()
    connection.close()
    request = httpx.Request("GET", "https://tms.test/shipment")
    response = httpx.Response(status_code, request=request)
    error = httpx.HTTPStatusError(
        "Fake TMS failure",
        request=request,
        response=response,
    )
    monkeypatch.setattr(
        dashboard,
        "TMSClient",
        lambda _key: FakeTMS(error=error),
    )

    result = _call_timeline(conversation_id)

    assert result["source"] == "local"
    assert expected_warning in result["warning"]
    assert result["timeline"][0]["event"] == "LOCAL_EVENT"


def test_tms_connection_error_falls_back_to_local_events(
    timeline_conversation, monkeypatch
):
    conversation_id, awb = timeline_conversation
    connection = store.db()
    connection.execute(
        "INSERT INTO timeline (awb, event, detail, created_at) "
        "VALUES (?, 'NDR_EVENT_RECEIVED', 'NDR received', ?)",
        (awb, "2026-01-02T00:00:00+00:00"),
    )
    connection.commit()
    connection.close()
    request = httpx.Request("GET", "https://tms.test/shipment")
    monkeypatch.setattr(
        dashboard,
        "TMSClient",
        lambda _key: FakeTMS(
            error=httpx.ConnectError("offline", request=request)
        ),
    )

    result = _call_timeline(conversation_id)

    assert result["source"] == "local"
    assert result["warning"] == "TMS timeline network request failed"
    assert result["timeline"][0]["event"] == "NDR_EVENT_RECEIVED"


def test_local_fallback_includes_messages_status_reminders_and_reconciliation(
    timeline_conversation, monkeypatch
):
    conversation_id, awb = timeline_conversation
    connection = store.db()
    connection.execute(
        """
        INSERT INTO timeline (awb, event, detail, created_at)
        VALUES (?, 'REMINDER_PREPARED', 'Reminder prepared', ?)
        """,
        (awb, "2026-01-02T00:00:00+00:00"),
    )
    connection.execute(
        """
        INSERT INTO timeline (awb, event, detail, created_at)
        VALUES (?, 'HUMAN_TAKEOVER', 'Assigned for review', ?)
        """,
        (awb, "2026-01-03T00:00:00+00:00"),
    )
    connection.execute(
        """
        INSERT INTO messages (conversation_id, role, text, created_at)
        VALUES (?, 'customer', 'private message', ?)
        """,
        (conversation_id, "2026-01-01T12:00:00+00:00"),
    )
    connection.execute(
        """
        INSERT INTO write_reconciliation
        (idempotency_key, awb, action, status, created_at, updated_at)
        VALUES ('local-write-key', ?, 'reattempt', 'confirmed', ?, ?)
        """,
        (
            awb,
            "2026-01-04T00:00:00+00:00",
            "2026-01-04T00:00:00+00:00",
        ),
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(dashboard, "TMS_API_KEY", "")

    result = _call_timeline(conversation_id)

    assert result["source"] == "local"
    assert {item["event"] for item in result["timeline"]} >= {
        "CUSTOMER_MESSAGE",
        "REMINDER_PREPARED",
        "HUMAN_TAKEOVER",
        "WRITE_RECONCILIATION",
    }
    assert all(item["source"] == "LOCAL" for item in result["timeline"])
    assert "local-write-key" not in json.dumps(result)


def test_both_tms_and_local_timeline_fail_with_readable_response(
    timeline_conversation, monkeypatch
):
    conversation_id, _ = timeline_conversation
    request = httpx.Request("GET", "https://tms.test/shipment")
    monkeypatch.setattr(
        dashboard,
        "TMSClient",
        lambda _key: FakeTMS(
            error=httpx.ConnectError("offline", request=request)
        ),
    )
    original_db = dashboard.db
    calls = 0

    def fail_local_fallback():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise sqlite3.OperationalError("private database detail")
        return original_db()

    monkeypatch.setattr(dashboard, "db", fail_local_fallback)

    result = _call_timeline(conversation_id)

    assert result["source"] == "unavailable"
    assert result["timeline"] == []
    assert "could not be loaded" in result["warning"]
    assert "private database detail" not in json.dumps(result)


def test_tms_timeline_sorts_and_deduplicates_events(
    timeline_conversation, monkeypatch
):
    conversation_id, _ = timeline_conversation
    duplicate = {
        "at": "2026-01-02T00:00:00Z",
        "event": "IN_TRANSIT",
        "detail": "In transit",
    }
    fake = FakeTMS(
        {
            "timeline": [
                {
                    "at": "2026-01-03T00:00:00Z",
                    "event": "OUT_FOR_DELIVERY",
                    "detail": "Out for delivery",
                },
                duplicate,
                duplicate.copy(),
            ]
        }
    )
    monkeypatch.setattr(dashboard, "TMSClient", lambda _key: fake)

    result = _call_timeline(conversation_id)

    assert [item["event"] for item in result["timeline"]] == [
        "IN_TRANSIT",
        "OUT_FOR_DELIVERY",
    ]


def test_missing_optional_tms_event_fields_are_normalized(
    timeline_conversation, monkeypatch
):
    conversation_id, _ = timeline_conversation
    monkeypatch.setattr(
        dashboard,
        "TMSClient",
        lambda _key: FakeTMS({"timeline": [{}]}),
    )

    result = _call_timeline(conversation_id)

    assert result["timeline"] == [
        {
            "at": None,
            "event": "UNKNOWN",
            "detail": "",
            "source": "TMS",
        }
    ]


def test_local_fallback_masks_phone_email_and_full_address(
    timeline_conversation, monkeypatch
):
    conversation_id, awb = timeline_conversation
    connection = store.db()
    connection.execute(
        """
        INSERT INTO timeline (awb, event, detail, created_at)
        VALUES (?, 'ADDRESS_UPDATED', ?, ?)
        """,
        (
            awb,
            "123 Main Road, Bengaluru 560001",
            "2026-01-02T00:00:00+00:00",
        ),
    )
    connection.execute(
        """
        INSERT INTO timeline (awb, event, detail, created_at)
        VALUES (?, 'CUSTOMER_NOTE', ?, ?)
        """,
        (
            awb,
            "Call 9876543210 or mail customer@example.com",
            "2026-01-03T00:00:00+00:00",
        ),
    )
    connection.execute(
        """
        INSERT INTO messages (conversation_id, role, text, created_at)
        VALUES (?, 'customer', ?, ?)
        """,
        (
            conversation_id,
            "Deliver to 123 Main Road 560001; call 9876543210",
            "2026-01-04T00:00:00+00:00",
        ),
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(dashboard, "TMS_API_KEY", "")

    result = _call_timeline(conversation_id)
    serialized = json.dumps(result)

    assert "123 Main Road" not in serialized
    assert "560001" not in serialized
    assert "9876543210" not in serialized
    assert "customer@example.com" not in serialized
    assert "[ADDRESS_MASKED]" in serialized or "hidden for privacy" in serialized


def test_main_awb_timeline_endpoint_validates_and_masks_local_events(
    timeline_conversation,
):
    _, awb = timeline_conversation
    connection = store.db()
    connection.execute(
        """
        INSERT INTO timeline (awb, event, detail, created_at)
        VALUES (?, 'ADDRESS_UPDATED', ?, ?)
        """,
        (
            awb,
            "12 High Street, 560001; call 9876543210",
            "2026-01-02T00:00:00+00:00",
        ),
    )
    connection.commit()
    connection.close()

    result = asyncio.run(
        main.shipment_timeline(
            awb,
            operator={"sub": "test-operator", "role": "admin"},
        )
    )

    assert result["timeline"][0]["source"] == "LOCAL"
    assert "12 High Street" not in json.dumps(result)
    assert "9876543210" not in json.dumps(result)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            main.shipment_timeline(
                "invalid awb",
                operator={"sub": "test-operator", "role": "admin"},
            )
        )
    assert exc_info.value.status_code == 422


def test_timeline_refresh_succeeds_after_previous_timeout(
    timeline_conversation, monkeypatch
):
    conversation_id, _ = timeline_conversation
    monkeypatch.setattr(dashboard, "TIMELINE_TMS_TIMEOUT_SECONDS", 0.01)

    class RecoveringTMS(FakeTMS):
        calls = 0

        async def shipment(self, _awb):
            self.__class__.calls += 1
            if self.__class__.calls == 1:
                await asyncio.sleep(0.05)
                return {"timeline": []}
            return {
                "timeline": [
                    {
                        "at": "2026-01-03T00:00:00Z",
                        "event": "DELIVERED",
                        "detail": "Shipment delivered",
                    }
                ]
            }

    monkeypatch.setattr(dashboard, "TMSClient", lambda _key: RecoveringTMS())

    first = _call_timeline(conversation_id)
    second = _call_timeline(conversation_id)

    assert first["source"] == "unavailable"
    assert "timed out" in first["warning"]
    assert second["source"] == "tms"
    assert second["timeline"][0]["event"] == "DELIVERED"


def test_timeline_frontend_has_timeout_finally_and_refresh_controls():
    html = dashboard.DASHBOARD_HTML

    assert 'id="timelineRefreshBtn"' in html
    assert "controller.abort()" in html
    assert "finally {" in html
    assert "refreshShipmentTimeline" in html
    assert "requestSequence !== timelineRequestSequence" in html
