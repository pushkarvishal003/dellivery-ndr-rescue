from fastapi.testclient import TestClient

from app.main import app
from app import store


def test_conversation_history_route(tmp_path, monkeypatch):
    database_path = tmp_path / "history.db"
    monkeypatch.setattr(store, "DATABASE_PATH", str(database_path))

    c = store.db()
    c.execute(
        """
        INSERT INTO conversations
        (id, awb, api_key, status, language, outcome, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "conversation-1",
            "AWB123",
            "secret-key",
            "open",
            "en",
            '{"action":"address_confirm","payload":{"address":"private"}}',
            "2026-01-01",
        )
    )
    c.execute(
        """
        INSERT INTO messages (conversation_id, role, text, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            "conversation-1",
            "customer",
            "என் முகவரி வீடு 10 தெரு, அஞ்சல் குறியீடு 560001, phone 9876543210",
            "2026-01-01T00:00:00+00:00",
        )
    )
    c.execute(
        """
        INSERT INTO messages (conversation_id, role, text, created_at)
        VALUES (?, ?, ?, ?)
        """,
        ("conversation-1", "assistant", "Hi", "2026-01-01T00:01:00+00:00")
    )
    c.execute(
        """
        INSERT INTO timeline (awb, event, detail, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            "AWB123",
            "HUMAN_TAKEOVER",
            "Conversation assigned to operator-private@example.com",
            "2026-01-01T00:02:00+00:00",
        )
    )
    c.commit()
    c.close()

    client = TestClient(app)
    response = client.get("/api/ops/conversations/conversation-1/history")

    assert response.status_code == 200
    assert response.json()["messages"] == [
        {
            "role": "customer",
            "actor": "Customer",
            "text": "Address details hidden for privacy.",
            "created_at": "2026-01-01T00:00:00+00:00",
        },
        {
            "role": "assistant",
            "actor": "AI",
            "text": "Hi",
            "created_at": "2026-01-01T00:01:00+00:00",
        },
    ]
    assert response.json()["conversation"]["outcome"] == "address_confirm"
    assert "api_key" not in response.json()["conversation"]
    assert "private" not in response.text
    assert "9876543210" not in response.text
    assert "560001" not in response.text

    detail_response = client.get("/api/conversations/conversation-1")
    assert detail_response.status_code == 200
    assert "api_key" not in detail_response.json()["conversation"]
    assert "9876543210" not in detail_response.text
    assert "560001" not in detail_response.text
    assert detail_response.json()["messages"][0]["actor"] == "Customer"

    activity_response = client.get(
        "/api/ops/conversations/conversation-1/activity"
    )
    assert activity_response.status_code == 200
    activity = activity_response.json()["activity"]
    assert [item["event"] for item in activity] == [
        "CUSTOMER_MESSAGE",
        "AI_RESPONSE",
        "HUMAN_TAKEOVER",
    ]
    assert [item["actor"] for item in activity] == [
        "Customer",
        "AI",
        "Human Operator",
    ]
    assert all(item["source"] == "LOCAL" for item in activity)
    assert activity[-1]["detail"] == "Conversation assigned for human review."


def test_shipment_conversation_history_normalizes_awb_and_sanitizes_outcome(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(store, "DATABASE_PATH", str(tmp_path / "history-list.db"))
    c = store.db()
    c.executemany(
        """
        INSERT INTO conversations
        (id, awb, api_key, status, language, outcome, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                "history-old",
                "awb123",
                "secret",
                "closed",
                "en",
                "not_ordered",
                "2026-01-01",
            ),
            (
                "history-new",
                " AWB123 ",
                "secret",
                "open",
                "hi",
                '{"action":"address_confirm","payload":{"address":"private"}}',
                "2026-01-02",
            ),
        ],
    )
    c.commit()
    c.close()

    with TestClient(app) as client:
        response = client.get("/api/ops/shipments/awb123/conversations")

    assert response.status_code == 200
    history = response.json()["conversations"]
    assert [item["id"] for item in history] == ["history-new", "history-old"]
    assert history[0]["outcome"] == "address_confirm"
    assert history[0]["message_count"] == 0
    assert "private" not in response.text


def test_conversation_history_route_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATABASE_PATH", str(tmp_path / "missing.db"))

    client = TestClient(app)
    response = client.get("/api/ops/conversations/does-not-exist/history")

    assert response.status_code == 404
