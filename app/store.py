import sqlite3
import os
from datetime import datetime, timezone
from .config import DATABASE_PATH

def db():
    os.makedirs(os.path.dirname(DATABASE_PATH) or ".", exist_ok=True)
    c = sqlite3.connect(DATABASE_PATH)
    c.row_factory = sqlite3.Row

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