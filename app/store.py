import sqlite3
import os
from datetime import datetime, timezone
from .config import DATABASE_PATH
from .config import SQLITE_BUSY_TIMEOUT_MS, SQLITE_WAL


SCHEMA_VERSION = 10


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

    if version < 9:
        migrations.extend(
            [
                '''
                CREATE TABLE IF NOT EXISTS whatsapp_contacts (
                    conversation_id TEXT PRIMARY KEY,
                    wa_id_hash TEXT NOT NULL,
                    phone_encrypted TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                ''',
                '''
                CREATE INDEX IF NOT EXISTS idx_whatsapp_contacts_hash
                ON whatsapp_contacts(wa_id_hash)
                ''',
                '''
                CREATE TABLE IF NOT EXISTS whatsapp_inbound_events (
                    message_id TEXT PRIMARY KEY,
                    wa_id_hash TEXT,
                    conversation_id TEXT,
                    received_at TEXT NOT NULL,
                    processed_at TEXT,
                    status TEXT NOT NULL DEFAULT 'received',
                    error_category TEXT
                )
                ''',
                '''
                CREATE INDEX IF NOT EXISTS idx_whatsapp_inbound_status
                ON whatsapp_inbound_events(status, received_at)
                ''',
            ]
        )
    if version < 10:
        migrations.extend(
            [
                "ALTER TABLE whatsapp_inbound_events ADD COLUMN reply_encrypted TEXT",
                "ALTER TABLE whatsapp_inbound_events ADD COLUMN send_status TEXT NOT NULL DEFAULT 'not_ready'",
                "ALTER TABLE whatsapp_inbound_events ADD COLUMN provider_message_id TEXT",
                "ALTER TABLE whatsapp_inbound_events ADD COLUMN send_attempted_at TEXT",
                """
                CREATE INDEX IF NOT EXISTS idx_whatsapp_send_status
                ON whatsapp_inbound_events(send_status, received_at)
                """,
            ]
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


# WHATSAPP STORAGE HELPERS

def save_whatsapp_contact(conversation_id, wa_id_hash, phone):
    """Store an encrypted WhatsApp phone mapping for a conversation."""
    if not conversation_id or not wa_id_hash or not phone:
        raise ValueError("Conversation ID, phone hash and phone are required.")

    from .security import encrypt_address

    encrypted_phone = encrypt_address(str(phone))
    now = datetime.now(timezone.utc).isoformat()

    c = db()
    try:
        c.execute(
            """
            INSERT INTO whatsapp_contacts
                (conversation_id, wa_id_hash, phone_encrypted, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                wa_id_hash=excluded.wa_id_hash,
                phone_encrypted=excluded.phone_encrypted,
                updated_at=excluded.updated_at
            """,
            (conversation_id, wa_id_hash, encrypted_phone, now, now),
        )
        c.commit()
    finally:
        c.close()


def find_whatsapp_contact(wa_id_hash):
    """Find a WhatsApp contact by keyed hash and decrypt its phone locally."""
    if not wa_id_hash:
        return None

    from .security import decrypt_address

    c = db()
    try:
        rows = c.execute(
            """
            SELECT conversation_id, wa_id_hash, phone_encrypted
            FROM whatsapp_contacts
            WHERE wa_id_hash=?
            ORDER BY updated_at DESC
            """,
            (wa_id_hash,),
        ).fetchall()

        if len(rows) != 1:
            return None

        row = dict(rows[0])
        row["phone"] = decrypt_address(row.pop("phone_encrypted"))
        return row
    finally:
        c.close()



def find_active_whatsapp_contact(wa_id_hash):
    """Return one unambiguous open conversation for a hashed WhatsApp sender."""
    if not wa_id_hash:
        return None

    from .security import decrypt_address

    c = db()
    try:
        rows = c.execute(
            """
            SELECT wc.conversation_id, wc.wa_id_hash, wc.phone_encrypted,
                   cv.status
            FROM whatsapp_contacts AS wc
            JOIN conversations AS cv ON cv.id = wc.conversation_id
            WHERE wc.wa_id_hash = ?
              AND cv.status = 'open'
            ORDER BY cv.created_at DESC
            """,
            (wa_id_hash,),
        ).fetchall()

        # Never guess if more than one open conversation matches this sender.
        if len(rows) != 1:
            return None

        result = dict(rows[0])
        result["phone"] = decrypt_address(result.pop("phone_encrypted"))
        return result
    finally:
        c.close()


def claim_whatsapp_inbound(message_id, wa_id_hash=None, conversation_id=None):
    """Atomically claim a Meta message ID. Returns False for duplicates."""
    if not message_id:
        raise ValueError("WhatsApp message ID is required.")

    now = datetime.now(timezone.utc).isoformat()
    c = db()
    try:
        cursor = c.execute(
            """
            INSERT OR IGNORE INTO whatsapp_inbound_events
                (message_id, wa_id_hash, conversation_id, received_at, status)
            VALUES (?, ?, ?, ?, 'received')
            """,
            (message_id, wa_id_hash, conversation_id, now),
        )
        c.commit()
        return cursor.rowcount == 1
    finally:
        c.close()


def update_whatsapp_inbound_event(
    message_id, status, error_category=None, conversation_id=None
):
    """Update inbound processing state without storing raw error or message text."""
    allowed = {"received", "processing", "processed", "failed"}
    if status not in allowed:
        raise ValueError("Invalid WhatsApp inbound status.")
    if not message_id:
        raise ValueError("WhatsApp message ID is required.")

    now = datetime.now(timezone.utc).isoformat()
    c = db()
    try:
        cursor = c.execute(
            """
            UPDATE whatsapp_inbound_events
            SET status=?,
                error_category=?,
                conversation_id=COALESCE(?, conversation_id),
                processed_at=CASE WHEN ? IN ('processed', 'failed') THEN ? ELSE processed_at END
            WHERE message_id=?
            """,
            (status, error_category, conversation_id, status, now, message_id),
        )
        c.commit()
        return cursor.rowcount == 1
    finally:
        c.close()


# WHATSAPP INBOUND REPLY DELIVERY HELPERS

def get_whatsapp_inbound_event(message_id):
    """Read an inbound event and decrypt its reply only for local sending."""
    if not message_id:
        return None

    from .security import decrypt_secret

    c = db()
    try:
        row = c.execute(
            "SELECT * FROM whatsapp_inbound_events WHERE message_id=?",
            (message_id,),
        ).fetchone()

        if not row:
            return None

        result = dict(row)
        encrypted = result.pop("reply_encrypted", None)
        result["reply_text"] = decrypt_secret(encrypted) if encrypted else None
        return result
    finally:
        c.close()

def save_whatsapp_reply(message_id, reply_text, conversation_id=None):
    """Encrypt and persist a reply once; never overwrite an existing reply."""
    if not message_id or not isinstance(reply_text, str) or not reply_text.strip():
        raise ValueError("Message ID and non-empty reply are required.")

    from .security import encrypt_secret

    encrypted = encrypt_secret(reply_text)
    now = datetime.now(timezone.utc).isoformat()

    c = db()
    try:
        cursor = c.execute(
            """
            UPDATE whatsapp_inbound_events
            SET reply_encrypted=?,
                send_status='ready',
                status='processed',
                conversation_id=COALESCE(?, conversation_id),
                processed_at=?,
                error_category=NULL
            WHERE message_id=?
              AND reply_encrypted IS NULL
              AND send_status='not_ready'
              AND status IN ('received', 'processing')
            """,
            (encrypted, conversation_id, now, message_id),
        )
        c.commit()
        return cursor.rowcount == 1
    finally:
        c.close()

def claim_whatsapp_send(message_id):
    """Atomically claim a ready reply. A sending/uncertain reply cannot be resent."""
    if not message_id:
        raise ValueError("WhatsApp message ID is required.")

    now = datetime.now(timezone.utc).isoformat()
    c = db()
    try:
        cursor = c.execute(
            """
            UPDATE whatsapp_inbound_events
            SET send_status='sending',
                send_attempted_at=?,
                error_category=NULL
            WHERE message_id=?
              AND send_status='ready'
              AND reply_encrypted IS NOT NULL
            """,
            (now, message_id),
        )
        c.commit()
        return cursor.rowcount == 1
    finally:
        c.close()

def finish_whatsapp_send(message_id, status, provider_message_id=None,
                         error_category=None):
    """Record Meta send result. Only a currently sending event can transition."""
    allowed = {"sent", "uncertain", "failed"}
    if status not in allowed:
        raise ValueError("Invalid WhatsApp send status.")
    if not message_id:
        raise ValueError("WhatsApp message ID is required.")
    if status == "sent" and not provider_message_id:
        raise ValueError("Provider message ID is required for sent status.")

    c = db()
    try:
        cursor = c.execute(
            """
            UPDATE whatsapp_inbound_events
            SET send_status=?,
                provider_message_id=COALESCE(?, provider_message_id),
                error_category=?
            WHERE message_id=?
              AND send_status='sending'
            """,
            (status, provider_message_id, error_category, message_id),
        )
        c.commit()
        return cursor.rowcount == 1
    finally:
        c.close()
