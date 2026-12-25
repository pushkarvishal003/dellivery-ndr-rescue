import asyncio
import time
import hashlib
import hmac
import json
import sqlite3

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from cryptography.fernet import Fernet

from app import auth, dashboard, main, security, store
from app import reminders


def temporary_database(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATABASE_PATH", str(tmp_path / "upgrade.db"))
    monkeypatch.setattr(
        security,
        "ADDRESS_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )
    return store.db()


def insert_write_reconciliation(c, key, awb, action, status, updated_at):
    c.execute(
        """
        INSERT INTO write_reconciliation
        (idempotency_key, awb, action, status, error_category,
         created_at, updated_at)
        VALUES (?, ?, ?, ?, NULL, ?, ?)
        """,
        (key, awb, action, status, updated_at, updated_at),
    )


def test_signed_operator_token_round_trip(monkeypatch):
    monkeypatch.setattr(auth, "OPERATOR_TOKEN_SECRET", "test-signing-secret")
    monkeypatch.setattr(auth, "OPERATOR_TOKEN_TTL_SECONDS", 60)
    token = auth.create_token("operator", "operator")
    payload = auth.verify_token(token)
    assert payload["sub"] == "operator"
    assert payload["role"] == "operator"


def test_invalid_operator_token_is_rejected(monkeypatch):
    monkeypatch.setattr(auth, "OPERATOR_TOKEN_SECRET", "test-signing-secret")
    try:
        auth.verify_token("invalid.token")
        assert False, "Expected invalid token"
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 401


def test_dashboard_requires_token_when_auth_enabled(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    monkeypatch.setattr(auth, "OPERATOR_AUTH_ENABLED", True)
    monkeypatch.setattr(auth, "OPERATOR_USERNAME", "operator")
    monkeypatch.setattr(auth, "OPERATOR_PASSWORD_HASH", "")
    monkeypatch.setattr(auth, "OPERATOR_TOKEN_SECRET", "test-signing-secret")

    client = TestClient(main.app, raise_server_exceptions=False)
    response = client.get("/api/ops/metrics")
    assert response.status_code == 401


def test_unique_awb_metrics(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('c1','AWB-DUP','k','open','en',NULL,'2026-01-01')"
    )
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('c2','AWB-DUP','k','resolved','en','reattempt_scheduled','2026-01-02')"
    )
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('c3','AWB-2','k','needs_human','en','rto_confirmed','2026-01-03')"
    )
    insert_write_reconciliation(
        c, "write-c2", "AWB-DUP", "reattempt", "confirmed", "2026-01-02"
    )
    insert_write_reconciliation(
        c, "write-c3", "AWB-2", "rto", "confirmed", "2026-01-03"
    )
    c.commit()
    c.close()

    async def call():
        return await dashboard.ops_metrics(operator={"sub": "test", "role": "admin"})

    metrics = asyncio.run(call())
    assert metrics["total"] == 2
    assert metrics["open"] == 0
    assert metrics["needs_human"] == 1
    assert metrics["resolved"] == 1
    assert metrics["rescued"] == 1
    assert metrics["rto_confirmed"] == 1
    assert metrics["conversation_count"] == 3


def test_dashboard_latest_status_kpis_and_filters(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    records = [
        ("old-open", "AWB-STATE", "open", None, "2026-01-01"),
        ("new-resolved", " awb-state ", "resolved", None, "2026-01-02"),
        ("current-open", "AWB-OPEN", "open", None, "2026-01-03"),
        ("current-human", "AWB-HUMAN", "needs_human", None, "2026-01-04"),
        ("current-closed", "AWB-CLOSED", "closed", None, "2026-01-05"),
        ("current-optout", "AWB-OPTOUT", "opted_out", "opt_out", "2026-01-06"),
        ("empty-awb", "", "open", None, "2026-01-07"),
        ("invalid-awb", "BAD/AWB", "resolved", None, "2026-01-08"),
        ("null-awb", None, "needs_human", None, "2026-01-09"),
    ]
    c.executemany(
        """
        INSERT INTO conversations
        (id,awb,api_key,status,language,outcome,created_at)
        VALUES (?,?,'k',?,'en',?,?)
        """,
        records,
    )
    c.commit()
    c.close()

    async def call():
        metrics = await dashboard.ops_metrics(
            operator={"sub": "test", "role": "admin"}
        )
        open_rows = await dashboard.ops_conversations(
            status="open", q="", latest_only=True,
            operator={"sub": "test", "role": "admin"}
        )
        resolved_rows = await dashboard.ops_conversations(
            status="resolved", q="", latest_only=True,
            operator={"sub": "test", "role": "admin"}
        )
        opted_out_rows = await dashboard.ops_conversations(
            status="opted_out", q="", latest_only=True,
            operator={"sub": "test", "role": "admin"}
        )
        human_rows = await dashboard.ops_conversations(
            status="needs_human", q="", latest_only=True,
            operator={"sub": "test", "role": "admin"}
        )
        closed_rows = await dashboard.ops_conversations(
            status="closed", q="", latest_only=True,
            operator={"sub": "test", "role": "admin"}
        )
        all_rows = await dashboard.ops_conversations(
            status="all", q="", latest_only=True,
            operator={"sub": "test", "role": "admin"}
        )
        history_rows = await dashboard.ops_conversations(
            status="open", q="", latest_only=False,
            operator={"sub": "test", "role": "admin"}
        )
        return (
            metrics, open_rows, resolved_rows, opted_out_rows,
            human_rows, closed_rows, all_rows, history_rows,
        )

    (
        metrics, open_rows, resolved_rows, opted_out_rows,
        human_rows, closed_rows, all_rows, history_rows,
    ) = asyncio.run(call())
    assert metrics["total_shipments"] == 5
    assert metrics["conversation_count"] == 9
    assert metrics["open"] == 1
    assert metrics["needs_human"] == 1
    assert metrics["resolved"] == 1
    assert metrics["opted_out"] == 1
    assert [row["id"] for row in open_rows["conversations"]] == [
        "empty-awb",
        "current-open",
    ]
    assert [row["id"] for row in resolved_rows["conversations"]] == [
        "invalid-awb",
        "new-resolved"
    ]
    assert [row["id"] for row in opted_out_rows["conversations"]] == [
        "current-optout"
    ]
    assert [row["id"] for row in human_rows["conversations"]] == [
        "null-awb",
        "current-human"
    ]
    assert [row["id"] for row in closed_rows["conversations"]] == [
        "current-closed"
    ]
    assert len(all_rows["conversations"]) == 8
    assert {row["id"] for row in history_rows["conversations"]} == {
        "old-open",
        "empty-awb",
        "current-open",
    }


def test_rescue_cost_counts_only_latest_confirmed_writes(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    monkeypatch.setattr(dashboard, "RESCUE_COST_PER_SHIPMENT", 175)

    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('rescue-old','RESCUE-1','k','open','en',NULL,'2026-01-01')"
    )
    action_by_shipment = {
        1: "reattempt",
        2: "address",
        3: "payment-mode",
        4: "reattempt",
        5: "address",
        6: "payment-mode",
    }
    for number, action in action_by_shipment.items():
        awb = " rescue-1 " if number == 1 else f"RESCUE-{number}"
        c.execute(
            """
            INSERT INTO conversations
            (id,awb,api_key,status,language,outcome,created_at)
            VALUES (?,?,'k','resolved','en','action_prepared',?)
            """,
            (f"rescue-{number}", awb, f"2026-01-{number + 1:02d}"),
        )
        insert_write_reconciliation(
            c,
            f"confirmed-rescue-{number}",
            f"RESCUE-{number}",
            action,
            "confirmed",
            f"2026-02-{number:02d}",
        )

    extra_records = [
        ("opted-out", "AWB-OPTOUT", "opted_out", "opt_out", "2026-02-10"),
        ("rto-later", "AWB-RTO", "closed", "rto_confirmed", "2026-02-11"),
        ("pending", "AWB-PENDING", "resolved", "reattempt_scheduled", "2026-02-12"),
        ("failed", "AWB-FAILED", "resolved", "address_updated", "2026-02-13"),
        ("uncertain", "AWB-UNCERTAIN", "resolved", "prepaid_updated", "2026-02-14"),
        ("no-write", "AWB-NO-WRITE", "resolved", "address_updated", "2026-02-15"),
        ("not-ordered", "AWB-NOT-ORDERED", "needs_human", "not_ordered", "2026-02-16"),
        ("invalid-write", "BAD/AWB", "resolved", "reattempt_scheduled", "2026-02-17"),
    ]
    c.executemany(
        """
        INSERT INTO conversations
        (id,awb,api_key,status,language,outcome,created_at)
        VALUES (?,?,'k',?,'en',?,?)
        """,
        extra_records,
    )
    insert_write_reconciliation(
        c, "opted-out-write", "AWB-OPTOUT", "address", "confirmed", "2026-03-01"
    )
    insert_write_reconciliation(
        c, "rto-rescue", "AWB-RTO", "reattempt", "confirmed", "2026-03-01"
    )
    insert_write_reconciliation(
        c, "rto-final", "AWB-RTO", "rto", "confirmed", "2026-03-02"
    )
    insert_write_reconciliation(
        c, "pending-write", "AWB-PENDING", "reattempt", "pending", "2026-03-03"
    )
    insert_write_reconciliation(
        c, "failed-write", "AWB-FAILED", "address", "failed", "2026-03-04"
    )
    insert_write_reconciliation(
        c,
        "uncertain-write",
        "AWB-UNCERTAIN",
        "payment-mode",
        "uncertain",
        "2026-03-05",
    )
    insert_write_reconciliation(
        c, "invalid-confirmed", "BAD/AWB", "reattempt", "confirmed", "2026-03-06"
    )
    c.commit()
    c.close()

    metrics = asyncio.run(
        dashboard.ops_metrics(operator={"sub": "test", "role": "admin"})
    )
    assert metrics["rescued"] == 7
    assert metrics["qualifying_rescued_shipments"] == 6
    assert metrics["rto_confirmed"] == 1
    assert metrics["rescue_cost_per_shipment"] == 175
    assert metrics["rescue_cost_currency"] == "INR"
    assert metrics["estimated_rescue_cost"] == 1050


def test_empty_dashboard_metrics_and_refresh_are_read_only(
    tmp_path, monkeypatch
):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO timeline (awb,event,detail,created_at) "
        "VALUES ('AWB-1','EXISTING','unchanged','2026-01-01')"
    )
    c.commit()
    c.close()

    async def call():
        first = await dashboard.ops_metrics(
            operator={"sub": "test", "role": "admin"}
        )
        second = await dashboard.ops_metrics(
            operator={"sub": "test", "role": "admin"}
        )
        return first, second

    first, second = asyncio.run(call())
    assert first["total_shipments"] == 0
    assert first["conversation_count"] == 0
    assert first["rescued"] == 0
    assert first["rto_confirmed"] == 0
    assert first["estimated_rescue_cost"] == 0
    assert second == first

    c = store.db()
    assert c.execute("SELECT COUNT(*) FROM timeline").fetchone()[0] == 1
    c.close()
    assert "qualifying_rescued_shipments" in dashboard.DASHBOARD_HTML
    assert 'currency: "INR"' in dashboard.DASHBOARD_HTML
    assert "not actual profit or confirmed savings" in dashboard.DASHBOARD_HTML


def test_return_to_ai_transition_is_explicit(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('human-1','AWB-HUMAN','k','needs_human','en',NULL,'2026-01-01')"
    )
    c.execute(
        "INSERT INTO conversation_reminders "
        "(conversation_id,state,due_at,reminded_at,handed_off_at) "
        "VALUES ('human-1','handed_off',NULL,NULL,100)"
    )
    c.commit()
    c.close()

    async def call():
        return await dashboard.return_conversation_to_ai(
            "human-1",
            operator={"sub": "operator-one", "role": "operator"},
        )

    result = asyncio.run(call())
    assert result["status"] == "open"
    c = store.db()
    try:
        conversation = c.execute(
            "SELECT status FROM conversations WHERE id='human-1'"
        ).fetchone()
        reminder = c.execute(
            "SELECT state, due_at FROM conversation_reminders "
            "WHERE conversation_id='human-1'"
        ).fetchone()
        event = c.execute(
            "SELECT event FROM timeline WHERE awb='AWB-HUMAN' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert conversation["status"] == "open"
        assert reminder["state"] == "handed_off"
        assert reminder["due_at"] is None
        assert event["event"] == "RETURN_TO_AI"
    finally:
        c.close()


def test_timeout_marks_reconciliation_uncertain(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('c-write','AWB-WRITE','k','open','en',NULL,'2026-01-01')"
    )
    c.commit()
    c.close()

    class TimeoutTMS:
        async def write(self, awb, action, payload, key):
            raise httpx.ReadTimeout("lost response")

    try:
        asyncio.run(
            main.perform_write(
                TimeoutTMS(),
                "c-write",
                "AWB-WRITE",
                "reattempt",
                {"date": "2026-12-25", "slot": "morning"},
            )
        )
        assert False, "Expected timeout"
    except httpx.ReadTimeout:
        pass

    c = store.db()
    try:
        row = c.execute(
            "SELECT status, error_category FROM write_reconciliation "
            "WHERE awb='AWB-WRITE'"
        ).fetchone()
        assert row["status"] == "uncertain"
        assert row["error_category"] == "network_or_timeout"
    finally:
        c.close()


def test_reminder_pending_provider_never_claims_delivery(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "")
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_WEBHOOK_URL", "")
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('r1','AWB-R1','k','open','en',NULL,'2026-01-01')"
    )
    c.execute(
        "INSERT INTO conversation_reminders "
        "(conversation_id,state,due_at,reminded_at,handed_off_at) "
        "VALUES ('r1','waiting_reply',100,NULL,NULL)"
    )
    c.execute(
        "INSERT INTO reminder_deliveries "
        "(conversation_id,provider,status,attempts,created_at,updated_at) "
        "VALUES ('r1','pending','pending',0,'2026-01-01','2026-01-01')"
    )
    c.commit()
    c.close()

    async def call():
        await reminders.deliver_pending_reminders()

    asyncio.run(call())
    c = store.db()
    try:
        row = c.execute(
            "SELECT status, attempts, delivered_at "
            "FROM reminder_deliveries WHERE conversation_id='r1'"
        ).fetchone()
        assert row["status"] == "not_configured"
        assert row["attempts"] == 0
        assert row["delivered_at"] is None
    finally:
        c.close()


def test_security_headers_present(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    client = TestClient(main.app, raise_server_exceptions=False)
    response = client.get("/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == "no-store"


def test_latest_only_conversations_preserves_history(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('old','AWB-H','k','closed','en',NULL,'2026-01-01')"
    )
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('new','AWB-H','k','open','en',NULL,'2026-01-02')"
    )
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('other','AWB-X','k','open','en',NULL,'2026-01-03')"
    )
    c.commit()
    c.close()

    async def call():
        latest = await dashboard.ops_conversations(
            status="all",
            q="",
            latest_only=True,
            operator={"sub": "test", "role": "admin"},
        )
        history = await dashboard.ops_shipment_conversations(
            "AWB-H",
            operator={"sub": "test", "role": "admin"},
        )
        return latest, history

    latest, history = asyncio.run(call())
    assert [row["awb"] for row in latest["conversations"]] == [
        "AWB-X",
        "AWB-H",
    ]
    assert [row["id"] for row in history["conversations"]] == ["new", "old"]


def test_live_ndr_empty_and_timeout_states(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.close()
    monkeypatch.setattr(dashboard, "TMS_API_KEY", "test-key")

    class EmptyTMS:
        def __init__(self, api_key):
            pass
        async def get_ndr(self, **kwargs):
            return {
                "rows": [],
                "complete": True,
                "warning": None,
                "fetched_pages": 1,
            }
        async def close(self):
            pass

    monkeypatch.setattr(dashboard, "TMSClient", EmptyTMS)
    async def call():
        return await dashboard.live_ndr(
            operator={"sub": "test", "role": "admin"}
        )

    result = asyncio.run(call())
    assert result["ndr"] == []
    assert result["complete"] is True
    assert result["fetched"] == 0


def test_live_ndr_refresh_succeeds_after_previous_failure(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.close()
    monkeypatch.setattr(dashboard, "TMS_API_KEY", "test-key")

    class FlakyTMS:
        calls = 0
        kwargs = []

        def __init__(self, api_key):
            assert api_key == "test-key"

        async def get_ndr(self, **kwargs):
            self.__class__.calls += 1
            self.__class__.kwargs.append(kwargs)
            if self.__class__.calls == 1:
                raise RuntimeError("fake TMS unavailable")
            return {
                "rows": [{"awb": "FAKE-AWB-REFRESH", "customer": {}}],
                "complete": True,
                "warning": None,
                "fetched_pages": 1,
            }

        async def close(self):
            pass

    monkeypatch.setattr(dashboard, "TMSClient", FlakyTMS)

    async def call():
        try:
            await dashboard.live_ndr(
                operator={"sub": "test", "role": "admin"}
            )
            assert False, "Expected first TMS request to fail"
        except HTTPException as exc:
            assert exc.status_code == 502

        return await dashboard.live_ndr(
            operator={"sub": "test", "role": "admin"}
        )

    result = asyncio.run(call())
    assert result["ndr"][0]["awb"] == "FAKE-AWB-REFRESH"
    assert result["fetched"] == 1
    assert FlakyTMS.calls == 2
    assert FlakyTMS.kwargs[-1]["timeout_seconds"] == 150


def test_existing_writes_are_added_to_reconciliation(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO writes "
        "(idempotency_key,awb,action,result) "
        "VALUES ('legacy-1','AWB-LEGACY','address','{\"ok\":true}')"
    )
    c.commit()
    c.close()

    async def call():
        return await dashboard.ops_write_reconciliation(
            operator={"sub": "test", "role": "admin"}
        )

    result = asyncio.run(call())
    row = next(
        item for item in result["writes"]
        if item["idempotency_key"] == "legacy-1"
    )
    assert row["status"] == "confirmed"
    assert row["awb"] == "AWB-LEGACY"


def test_timeline_tms_failure_returns_local_fallback(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('timeline-1','AWB-T','k','open','en',NULL,'2026-01-01')"
    )
    c.execute(
        "INSERT INTO timeline "
        "(awb,event,detail,created_at) "
        "VALUES ('AWB-T','LOCAL_EVENT','Local activity','2026-01-01T00:00:00Z')"
    )
    c.commit()
    c.close()
    monkeypatch.setattr(dashboard, "TMS_API_KEY", "test-key")

    class FailingTMS:
        def __init__(self, api_key):
            pass
        async def shipment(self, awb):
            raise httpx.ReadTimeout("timeout")
        async def close(self):
            pass

    monkeypatch.setattr(dashboard, "TMSClient", FailingTMS)

    async def call():
        return await dashboard.ops_shipment_timeline(
            "timeline-1",
            operator={"sub": "test", "role": "admin"},
        )

    result = asyncio.run(call())
    assert result["source"] == "local"
    assert result["warning"]
    assert result["timeline"][0]["event"] == "LOCAL_EVENT"


def test_webhook_duplicate_ndr_is_idempotent(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)

    async def call():
        first = await main.ndr_webhook({"awb": "AWB-WEBHOOK", "language": "en"})
        second = await main.ndr_webhook({"awb": "AWB-WEBHOOK", "language": "en"})
        return first, second

    first, second = asyncio.run(call())
    assert first["accepted"] is True
    assert first["duplicate"] is False
    assert second["accepted"] is True
    assert second["duplicate"] is True
    assert first["conversation_id"] == second["conversation_id"]


def test_webhook_missing_awb_and_invalid_payload(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)

    async def call():
        try:
            await main.ndr_webhook({})
            assert False, "Expected missing AWB error"
        except Exception as exc:
            missing_status = getattr(exc, "status_code", None)

        try:
            await main.ndr_webhook({"shipment": None})
            assert False, "Expected invalid payload error"
        except Exception as exc:
            invalid_status = getattr(exc, "status_code", None)
        return missing_status, invalid_status

    missing_status, invalid_status = asyncio.run(call())
    assert missing_status == 400
    assert invalid_status == 400


def test_brand_config_defaults_and_cost_metric(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    c = store.db()
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('cost-1','AWB-COST','k','resolved','en','reattempt_scheduled','2026-01-01')"
    )
    insert_write_reconciliation(
        c,
        "cost-write",
        "AWB-COST",
        "reattempt",
        "confirmed",
        "2026-01-01",
    )
    c.commit()
    c.close()
    monkeypatch.setattr(dashboard, "RESCUE_COST_PER_SHIPMENT", 12.5)

    async def call():
        metrics = await dashboard.ops_metrics(
            operator={"sub": "test", "role": "admin"}
        )
        brand = await main.brand_config()
        return metrics, brand

    metrics, brand = asyncio.run(call())
    assert metrics["rescued"] == 1
    assert metrics["estimated_rescue_cost"] == 12.5
    assert set(brand["supported_languages"]) == {"en", "hi", "hinglish", "ta"}


def test_chat_page_and_customer_routes_exist(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    client = TestClient(main.app, raise_server_exceptions=False)
    page = client.get("/chat")
    assert page.status_code == 200
    assert "Customer Chat" in page.text


def test_webhook_signature_missing_invalid_and_replay(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "webhook-test-secret")
    monkeypatch.setattr(main, "WEBHOOK_SIGNATURE_HEADER", "X-Webhook-Signature")
    monkeypatch.setattr(main, "WEBHOOK_TIMESTAMP_HEADER", "X-Webhook-Timestamp")
    monkeypatch.setattr(main, "WEBHOOK_EVENT_ID_HEADER", "X-Webhook-Event-ID")
    monkeypatch.setattr(main, "WEBHOOK_REPLAY_WINDOW_SECONDS", 300)

    client = TestClient(main.app)
    payload = {"awb": "AWB-SIGNED", "language": "en"}
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    timestamp = str(int(time.time()))
    signature = hmac.new(
        b"webhook-test-secret",
        body,
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "X-Webhook-Signature": "sha256=" + signature,
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Event-ID": "event-signature-1",
        "Content-Type": "application/json",
    }

    missing = client.post(
        "/api/webhooks/ndr",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert missing.status_code == 401

    invalid_headers = dict(headers)
    invalid_headers["X-Webhook-Signature"] = "sha256=" + ("0" * 64)
    invalid = client.post(
        "/api/webhooks/ndr",
        content=body,
        headers=invalid_headers,
    )
    assert invalid.status_code == 401

    first = client.post(
        "/api/webhooks/ndr",
        content=body,
        headers=headers,
    )
    assert first.status_code == 200
    assert first.json()["duplicate"] is False

    replay = client.post(
        "/api/webhooks/ndr",
        content=body,
        headers=headers,
    )
    assert replay.status_code == 409


def test_webhook_missing_awb_does_not_consume_event(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "webhook-test-secret")
    monkeypatch.setattr(main, "WEBHOOK_SIGNATURE_HEADER", "X-Webhook-Signature")
    monkeypatch.setattr(main, "WEBHOOK_TIMESTAMP_HEADER", "X-Webhook-Timestamp")
    monkeypatch.setattr(main, "WEBHOOK_EVENT_ID_HEADER", "X-Webhook-Event-ID")

    client = TestClient(main.app)
    body = b'{"language":"en"}'
    timestamp = str(int(time.time()))
    signature = hmac.new(
        b"webhook-test-secret",
        body,
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "X-Webhook-Signature": "sha256=" + signature,
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Event-ID": "event-missing-awb",
        "Content-Type": "application/json",
    }

    first = client.post(
        "/api/webhooks/ndr",
        content=body,
        headers=headers,
    )
    assert first.status_code == 400

    c = store.db()
    try:
        count = c.execute(
            "SELECT COUNT(*) FROM webhook_events WHERE event_id='event-missing-awb'"
        ).fetchone()[0]
        assert count == 0
    finally:
        c.close()


def test_webhook_processing_failure_releases_event_for_retry(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "WEBHOOK_SECRET", "webhook-test-secret")
    monkeypatch.setattr(main, "WEBHOOK_SIGNATURE_HEADER", "X-Webhook-Signature")
    monkeypatch.setattr(main, "WEBHOOK_TIMESTAMP_HEADER", "X-Webhook-Timestamp")
    monkeypatch.setattr(main, "WEBHOOK_EVENT_ID_HEADER", "X-Webhook-Event-ID")
    monkeypatch.setattr(main, "WEBHOOK_REPLAY_WINDOW_SECONDS", 300)

    c = store.db()
    c.execute(
        """
        CREATE TRIGGER fail_webhook_conversation
        BEFORE INSERT ON conversations
        WHEN NEW.awb='AWB-RETRY'
        BEGIN
            SELECT RAISE(ABORT, 'simulated conversation failure');
        END
        """
    )
    c.commit()
    c.close()

    client = TestClient(main.app, raise_server_exceptions=False)
    payload = {"awb": "AWB-RETRY", "language": "en"}
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    timestamp = str(int(time.time()))
    signature = hmac.new(
        b"webhook-test-secret",
        body,
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "X-Webhook-Signature": "sha256=" + signature,
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Event-ID": "event-retry-1",
        "Content-Type": "application/json",
    }

    first = client.post(
        "/api/webhooks/ndr",
        content=body,
        headers=headers,
    )
    assert first.status_code == 500

    c = store.db()
    event_count = c.execute(
        "SELECT COUNT(*) FROM webhook_events WHERE event_id='event-retry-1'"
    ).fetchone()[0]
    c.execute("DROP TRIGGER fail_webhook_conversation")
    c.commit()
    c.close()
    assert event_count == 0

    retry = client.post(
        "/api/webhooks/ndr",
        content=body,
        headers=headers,
    )
    assert retry.status_code == 200
    assert retry.json()["duplicate"] is False


def test_webhook_opted_out_customer_is_not_reopened(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    c = store.db()
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('opted','AWB-OPTED','k','opted_out','en','opt_out','2026-01-01')"
    )
    c.commit()
    c.close()

    async def call():
        return await main.ndr_webhook(
            {"awb": "AWB-OPTED", "language": "en"},
            request=None,
        )

    result = asyncio.run(call())
    assert result["accepted"] is True
    assert result["duplicate"] is True
    assert result["conversation_id"] == "opted"


def test_mock_reminder_provider_never_claims_external_delivery(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "mock")
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER_WEBHOOK_URL", "")

    c = store.db()
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('mock-reminder','AWB-MOCK','k','open','en',NULL,'2026-01-01')"
    )
    c.execute(
        "INSERT INTO conversation_reminders "
        "(conversation_id,state,due_at,reminded_at,handed_off_at) "
        "VALUES ('mock-reminder','waiting_reply',100,NULL,NULL)"
    )
    c.execute(
        "INSERT INTO reminder_deliveries "
        "(conversation_id,provider,status,attempts,created_at,updated_at) "
        "VALUES ('mock-reminder','mock','pending',0,'2026-01-01','2026-01-01')"
    )
    c.commit()
    c.close()

    asyncio.run(reminders.deliver_pending_reminders())

    c = store.db()
    try:
        row = c.execute(
            "SELECT status, delivered_at, provider_reference, idempotency_key "
            "FROM reminder_deliveries WHERE conversation_id='mock-reminder'"
        ).fetchone()
        assert row["status"] == "queued"
        assert row["delivered_at"] is None
        assert row["provider_reference"] == "MOCK-mock-reminder"
        assert row["idempotency_key"].startswith("reminder:")
    finally:
        c.close()


def test_customer_chat_signed_verification(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "CHAT_VERIFICATION_MODE", "signed")
    monkeypatch.setattr(main, "CHAT_VERIFICATION_SECRET", "chat-test-secret")
    monkeypatch.setattr(main, "CHAT_TOKEN_SECRET", "chat-token-secret")
    monkeypatch.setattr(auth, "CHAT_TOKEN_SECRET", "chat-token-secret")
    monkeypatch.setattr(auth, "CHAT_TOKEN_TTL_SECONDS", 900)

    client = TestClient(main.app)
    missing = client.post(
        "/api/chat/conversations",
        json={"awb": "AWB-CHAT"},
    )
    assert missing.status_code == 401

    invalid = client.post(
        "/api/chat/conversations",
        json={"awb": "AWB-CHAT"},
        headers={"X-Chat-Verification": "wrong"},
    )
    assert invalid.status_code == 401


def test_chat_demo_and_short_lived_session(tmp_path, monkeypatch):
    temporary_database(tmp_path, monkeypatch)
    client = TestClient(main.app)

    monkeypatch.setattr(main, "CHAT_VERIFICATION_MODE", "demo")
    demo = client.post("/api/chat/session", json={"awb": "AWB-DEMO"})
    assert demo.status_code == 200
    assert demo.json()["demo"] is True

    monkeypatch.setattr(main, "CHAT_VERIFICATION_MODE", "signed")
    monkeypatch.setattr(main, "CHAT_VERIFICATION_SECRET", "customer-code")
    monkeypatch.setattr(main, "CHAT_TOKEN_SECRET", "chat-token-secret")
    monkeypatch.setattr(main, "CHAT_TOKEN_TTL_SECONDS", 900)
    monkeypatch.setattr(auth, "CHAT_TOKEN_SECRET", "chat-token-secret")
    monkeypatch.setattr(auth, "CHAT_TOKEN_TTL_SECONDS", 900)

    missing = client.post(
        "/api/chat/session",
        json={"awb": "AWB-PROD"},
    )
    assert missing.status_code == 401

    issued = client.post(
        "/api/chat/session",
        json={"awb": "AWB-PROD", "verification_code": "customer-code"},
    )
    assert issued.status_code == 200
    assert issued.json()["demo"] is False
    assert issued.json()["chat_token"]


def test_concurrent_reminder_delivery_claims_once(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('reminder-claim','AWB-RC','k','open','en',NULL,'2026-01-01')"
    )
    c.execute(
        "INSERT INTO conversation_reminders "
        "(conversation_id,state,due_at,reminded_at,handed_off_at) "
        "VALUES ('reminder-claim','waiting_reply',100,NULL,NULL)"
    )
    c.execute(
        "INSERT INTO reminder_deliveries "
        "(conversation_id,provider,status,attempts,created_at,updated_at) "
        "VALUES ('reminder-claim','mock','pending',0,'2026-01-01','2026-01-01')"
    )
    c.commit()
    c.close()
    monkeypatch.setattr(reminders, "REMINDER_PROVIDER", "mock")

    async def call():
        await asyncio.gather(
            reminders.deliver_pending_reminders(),
            reminders.deliver_pending_reminders(),
        )

    asyncio.run(call())

    c = store.db()
    try:
        row = c.execute(
            "SELECT status, attempts, provider_reference, idempotency_key "
            "FROM reminder_deliveries WHERE conversation_id='reminder-claim'"
        ).fetchone()
        assert row["status"] == "queued"
        assert row["attempts"] == 1
        assert row["provider_reference"] == "MOCK-reminder-claim"
        assert row["idempotency_key"].startswith("reminder:")
    finally:
        c.close()


def test_reminder_timeout_becomes_uncertain(tmp_path, monkeypatch):
    c = temporary_database(tmp_path, monkeypatch)
    c.execute(
        "INSERT INTO conversations "
        "(id,awb,api_key,status,language,outcome,created_at) "
        "VALUES ('reminder-timeout','AWB-RT','k','open','en',NULL,'2026-01-01')"
    )
    c.execute(
        "INSERT INTO conversation_reminders "
        "(conversation_id,state,due_at,reminded_at,handed_off_at) "
        "VALUES ('reminder-timeout','waiting_reply',100,NULL,NULL)"
    )
    c.execute(
        "INSERT INTO reminder_deliveries "
        "(conversation_id,provider,status,attempts,created_at,updated_at) "
        "VALUES ('reminder-timeout','timeout','pending',0,'2026-01-01','2026-01-01')"
    )
    c.commit()
    c.close()

    class TimeoutProvider:
        async def send(self, conversation_id, awb, text, idempotency_key=None):
            return {"status": "timeout", "error_category": "provider_timeout"}

    monkeypatch.setattr(reminders, "get_reminder_provider", lambda: TimeoutProvider())

    asyncio.run(reminders.deliver_pending_reminders())

    c = store.db()
    try:
        row = c.execute(
            "SELECT status, attempts, provider_reference, idempotency_key "
            "FROM reminder_deliveries WHERE conversation_id='reminder-timeout'"
        ).fetchone()
        assert row["status"] == "uncertain"
        assert row["attempts"] == 1
        assert row["provider_reference"] is None
        assert row["idempotency_key"].startswith("reminder:")
    finally:
        c.close()


def test_reminder_delivery_migration_preserves_and_separates_references(
    tmp_path, monkeypatch
):
    database_path = tmp_path / "legacy-reminders.db"
    c = sqlite3.connect(database_path)
    c.execute(
        "CREATE TABLE schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    c.execute(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (4, '2026-01-01T00:00:00+00:00')"
    )
    c.execute("""
        CREATE TABLE reminder_deliveries (
            conversation_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            provider_reference TEXT,
            error_category TEXT,
            delivered_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    c.executemany(
        """
        INSERT INTO reminder_deliveries
        (conversation_id, provider, status, attempts, provider_reference,
         created_at, updated_at)
        VALUES (?, 'mock', 'delivered', 1, ?, '2026-01-01', '2026-01-01')
        """,
        [
            ("legacy-key", "reminder:stable-legacy-key"),
            ("legacy-reference", "provider-reference-123"),
        ],
    )
    c.commit()
    c.close()

    monkeypatch.setattr(store, "DATABASE_PATH", str(database_path))
    c = store.db()
    try:
        rows = {
            row["conversation_id"]: row
            for row in c.execute(
                "SELECT conversation_id, provider_reference, idempotency_key "
                "FROM reminder_deliveries"
            ).fetchall()
        }
        assert rows["legacy-key"]["provider_reference"] is None
        assert rows["legacy-key"]["idempotency_key"] == (
            "reminder:stable-legacy-key"
        )
        assert rows["legacy-reference"]["provider_reference"] == (
            "provider-reference-123"
        )
        assert rows["legacy-reference"]["idempotency_key"] is None
        assert c.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == store.SCHEMA_VERSION
        delivery_columns = {
            row["name"]
            for row in c.execute("PRAGMA table_info(reminder_deliveries)")
        }
        assert {"next_attempt_at", "message_text", "provider_accepted"} <= (
            delivery_columns
        )
        assert {
            row["name"]
            for row in c.execute(
                "PRAGMA table_info(conversation_processing_claims)"
            )
        } == {
            "conversation_id",
            "claim_token",
            "lease_expires_at",
        }
    finally:
        c.close()
