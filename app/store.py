import sqlite3
import os
from datetime import datetime, timezone
from .config import DATABASE_PATH
from .config import SQLITE_BUSY_TIMEOUT_MS, SQLITE_WAL


SCHEMA_VERSION = 8


def _apply_migrations(c):
    c.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )

    version = c.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
    ).fetchone()[0]

    migrations = []

    if version < 1:
        migrations.append("""
            CREATE TABLE IF NOT EXISTS writes (
                idempotency_key TEXT PRIMARY KEY,
                awb TEXT,
                action TEXT,
                result TEXT
            )
        """)
        migrations.append("""
            CREATE TABLE IF NOT EXISTS rto_write_claims (
                idempotency_key TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

    if version < 2:
        migrations.append("""
            CREATE TABLE IF NOT EXISTS conversation_reminders (
                conversation_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                due_at REAL,
                reminded_at REAL,
                handed_off_at REAL
            )
        """)

    if version < 3:
        migrations.append("""
            CREATE TABLE IF NOT EXISTS write_reconciliation (
                idempotency_key TEXT PRIMARY KEY,
                awb TEXT NOT NULL,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                error_category TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

    if version < 4:
        migrations.append("""
            CREATE TABLE IF NOT EXISTS webhook_events (
                event_id TEXT PRIMARY KEY,
                awb TEXT,
                received_at TEXT NOT NULL
            )
        """)
        migrations.append("""
            INSERT OR IGNORE INTO write_reconciliation
            (idempotency_key, awb, action, status, error_category,
             created_at, updated_at)
            SELECT
                idempotency_key,
                COALESCE(awb, ''),
                COALESCE(action, 'unknown'),
                CASE WHEN result IS NULL THEN 'uncertain' ELSE 'confirmed' END,
                CASE WHEN result IS NULL THEN 'legacy_write_result_missing' ELSE NULL END,
                CURRENT_TIMESTAMP,
                CURRENT_TIMESTAMP
            FROM writes
        """)
        migrations.append("""
            CREATE TABLE IF NOT EXISTS reminder_deliveries (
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

    if version < 5:
        reminder_columns = {
            row["name"]
            for row in c.execute("PRAGMA table_info(reminder_deliveries)")
        }
        if "idempotency_key" not in reminder_columns:
            migrations.append(
                "ALTER TABLE reminder_deliveries "
                "ADD COLUMN idempotency_key TEXT"
            )
        migrations.append("""
            UPDATE reminder_deliveries
            SET idempotency_key=provider_reference,
                provider_reference=NULL
            WHERE idempotency_key IS NULL
              AND provider_reference LIKE 'reminder:%'
        """)

    if version < 6:
        reminder_columns = {
            row["name"]
            for row in c.execute("PRAGMA table_info(conversation_reminders)")
        }
        if "reason" not in reminder_columns:
            migrations.append(
                "ALTER TABLE conversation_reminders ADD COLUMN reason TEXT"
            )

        delivery_columns = {
            row["name"]
            for row in c.execute("PRAGMA table_info(reminder_deliveries)")
        }
        if "next_attempt_at" not in delivery_columns:
            migrations.append(
                "ALTER TABLE reminder_deliveries ADD COLUMN next_attempt_at REAL"
            )
        if "message_text" not in delivery_columns:
            migrations.append(
                "ALTER TABLE reminder_deliveries ADD COLUMN message_text TEXT"
            )
        if "provider_accepted" not in delivery_columns:
            migrations.append(
                "ALTER TABLE reminder_deliveries "
                "ADD COLUMN provider_accepted INTEGER NOT NULL DEFAULT 0"
            )
        migrations.extend(
            [
                """
                CREATE INDEX IF NOT EXISTS idx_reminder_state_due
                ON conversation_reminders(state, due_at)
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_reminder_delivery_retry
                ON reminder_deliveries(status, next_attempt_at)
                """,
                """
                CREATE TABLE IF NOT EXISTS reminder_scheduler_state (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    last_run_at TEXT,
                    last_error TEXT
                )
                """,
                """
                INSERT OR IGNORE INTO reminder_scheduler_state
                (id, last_run_at, last_error)
                VALUES (1, NULL, NULL)
                """,
            ]
        )

    if version < 7:
        migrations.extend(
            [
                """
                CREATE TABLE IF NOT EXISTS conversation_processing_claims (
                    conversation_id TEXT PRIMARY KEY,
                    claim_token TEXT NOT NULL,
                    lease_expires_at REAL NOT NULL
                )
                """,
            ]
        )

    if 6 <= version < 8:
        delivery_columns = {
            row["name"]
            for row in c.execute("PRAGMA table_info(reminder_deliveries)")
        }
        if "provider_accepted" not in delivery_columns:
            migrations.append(
                "ALTER TABLE reminder_deliveries "
                "ADD COLUMN provider_accepted INTEGER NOT NULL DEFAULT 0"
            )

    c.execute("BEGIN IMMEDIATE")
    try:
        for statement in migrations:
            c.execute(statement)
        c.execute(
            "INSERT OR IGNORE INTO schema_migrations "
            "(version, applied_at) VALUES (?, ?)",
            (SCHEMA_VERSION, datetime.now(timezone.utc).isoformat()),
        )
        c.commit()
    except Exception:
        c.rollback()
        raise

def db():
    os.makedirs(os.path.dirname(DATABASE_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DATABASE_PATH)
    c.row_factory = sqlite3.Row
    c.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    if SQLITE_WAL:
        c.execute("PRAGMA journal_mode=WAL")

    c.execute("""CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY, awb TEXT, api_key TEXT, status TEXT,
        language TEXT, outcome TEXT, created_at TEXT
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT, role TEXT, text TEXT, created_at TEXT
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS timeline (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        awb TEXT, event TEXT, detail TEXT, created_at TEXT
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS writes (
        idempotency_key TEXT PRIMARY KEY,
        awb TEXT, action TEXT, result TEXT
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS rto_write_claims (
        idempotency_key TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS conversation_reminders (
        conversation_id TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        due_at REAL,
        reminded_at REAL,
        handed_off_at REAL,
        reason TEXT
    )""")

    c.execute("""
        CREATE TABLE IF NOT EXISTS write_reconciliation (
            idempotency_key TEXT PRIMARY KEY,
            awb TEXT NOT NULL,
            action TEXT NOT NULL,
            status TEXT NOT NULL,
            error_category TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS reminder_deliveries (
            conversation_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            provider_reference TEXT,
            idempotency_key TEXT,
            error_category TEXT,
            delivered_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            next_attempt_at REAL,
            message_text TEXT,
            provider_accepted INTEGER NOT NULL DEFAULT 0
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS webhook_events (
            event_id TEXT PRIMARY KEY,
            awb TEXT,
            received_at TEXT NOT NULL
        )
    """)

    _apply_migrations(c)

    c.commit()
    return c

def event(awb, event_name, detail=""):
    c = db()
    try:
        c.execute(
            "INSERT INTO timeline (awb,event,detail,created_at) VALUES (?,?,?,?)",
            (awb, event_name, detail, datetime.now(timezone.utc).isoformat())
        )
        c.commit()
    finally:
        c.close()

def add_message(cid, role, text):
    c = db()
    try:
        c.execute(
            "INSERT INTO messages (conversation_id,role,text,created_at) VALUES (?,?,?,?)",
            (cid, role, text, datetime.now(timezone.utc).isoformat())
        )
        c.commit()
    finally:
        c.close()

def get_conversation(cid):
    c = db()
    try:
        row = c.execute(
            "SELECT * FROM conversations WHERE id=?", (cid,)
        ).fetchone()
        msgs = c.execute(
            "SELECT role,text FROM messages WHERE conversation_id=? ORDER BY id",
            (cid,)
        ).fetchall()
        return dict(row) if row else None, [dict(x) for x in msgs]
    finally:
        c.close()
