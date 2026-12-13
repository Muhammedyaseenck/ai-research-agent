
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "chats.db"


@contextmanager
def get_connection():
    """Open the database, commit successful changes, and always close."""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Create tables and safely migrate existing databases."""
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                owner_id TEXT
            )
            """
        )

        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(conversations)"
            ).fetchall()
        }

        if "owner_id" not in columns:
            conn.execute(
                "ALTER TABLE conversations ADD COLUMN owner_id TEXT"
            )

        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_conversations_owner
            ON conversations(owner_id)
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                report_json TEXT,
                FOREIGN KEY (conversation_id)
                    REFERENCES conversations(id) ON DELETE CASCADE
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visitor_daily_usage (
                visitor_id TEXT NOT NULL,
                usage_date TEXT NOT NULL,
                request_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (visitor_id, usage_date)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS global_daily_usage (
                usage_date TEXT PRIMARY KEY,
                request_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )


def today_utc():
    return datetime.now(timezone.utc).date().isoformat()


def list_conversations(owner_id):
    """Return only this visitor's conversations, newest first."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, title, created_at
            FROM conversations
            WHERE owner_id = ?
            ORDER BY created_at DESC
            """,
            (owner_id,),
        ).fetchall()

    return [dict(row) for row in rows]


def get_conversation(conv_id, owner_id):
    """Return a visitor-owned conversation, or None."""
    with get_connection() as conn:
        conv = conn.execute(
            """
            SELECT id, title, created_at
            FROM conversations
            WHERE id = ? AND owner_id = ?
            """,
            (conv_id, owner_id),
        ).fetchone()

        if conv is None:
            return None

        rows = conn.execute(
            """
            SELECT role, content, report_json
            FROM messages
            WHERE conversation_id = ?
            ORDER BY id
            """,
            (conv_id,),
        ).fetchall()

    messages = []
    for row in rows:
        report = (
            json.loads(row["report_json"])
            if row["report_json"]
            else None
        )
        messages.append(
            {
                "role": row["role"],
                "content": row["content"],
                "report": report,
            }
        )

    result = dict(conv)
    result["messages"] = messages
    return result


def save_exchange(
    conv_id,
    owner_id,
    title,
    created_at,
    user_text,
    assistant_text,
    report,
):
    """Save a question and answer for the correct visitor."""
    with get_connection() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO conversations
                (id, title, created_at, owner_id)
            VALUES (?, ?, ?, ?)
            """,
            (conv_id, title, created_at, owner_id),
        )

        conversation = conn.execute(
            """
            SELECT id FROM conversations
            WHERE id = ? AND owner_id = ?
            """,
            (conv_id, owner_id),
        ).fetchone()

        if conversation is None:
            raise ValueError("Conversation does not belong to this visitor")

        conn.execute(
            """
            INSERT INTO messages
                (conversation_id, role, content, report_json)
            VALUES (?, 'user', ?, NULL)
            """,
            (conv_id, user_text),
        )

        conn.execute(
            """
            INSERT INTO messages
                (conversation_id, role, content, report_json)
            VALUES (?, 'assistant', ?, ?)
            """,
            (conv_id, assistant_text, json.dumps(report)),
        )


def delete_conversation(conv_id, owner_id):
    """Delete only a conversation belonging to this visitor."""
    with get_connection() as conn:
        cursor = conn.execute(
            """
            DELETE FROM conversations
            WHERE id = ? AND owner_id = ?
            """,
            (conv_id, owner_id),
        )

    return cursor.rowcount > 0


def reserve_daily_usage(visitor_id, visitor_limit=3, global_limit=50):
    """
    Atomically reserve one request against visitor and global daily limits.
    Uses UTC calendar dates.
    """
    usage_date = today_utc()

    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")

        visitor_row = conn.execute(
            """
            SELECT request_count
            FROM visitor_daily_usage
            WHERE visitor_id = ? AND usage_date = ?
            """,
            (visitor_id, usage_date),
        ).fetchone()

        global_row = conn.execute(
            """
            SELECT request_count
            FROM global_daily_usage
            WHERE usage_date = ?
            """,
            (usage_date,),
        ).fetchone()

        visitor_count = (
            visitor_row["request_count"] if visitor_row else 0
        )
        global_count = (
            global_row["request_count"] if global_row else 0
        )

        if visitor_count >= visitor_limit:
            return {
                "allowed": False,
                "reason": "visitor_limit",
                "remaining": 0,
            }

        if global_count >= global_limit:
            return {
                "allowed": False,
                "reason": "global_limit",
                "remaining": max(0, visitor_limit - visitor_count),
            }

        conn.execute(
            """
            INSERT INTO visitor_daily_usage
                (visitor_id, usage_date, request_count)
            VALUES (?, ?, 1)
            ON CONFLICT(visitor_id, usage_date)
            DO UPDATE SET request_count = request_count + 1
            """,
            (visitor_id, usage_date),
        )

        conn.execute(
            """
            INSERT INTO global_daily_usage
                (usage_date, request_count)
            VALUES (?, 1)
            ON CONFLICT(usage_date)
            DO UPDATE SET request_count = request_count + 1
            """,
            (usage_date,),
        )

        return {
            "allowed": True,
            "reason": None,
            "remaining": max(0, visitor_limit - visitor_count - 1),
        }


def get_daily_usage(visitor_id, visitor_limit=3, global_limit=50):
    """Return the visitor's remaining questions and global availability."""
    usage_date = today_utc()

    with get_connection() as conn:
        visitor_row = conn.execute(
            """
            SELECT request_count
            FROM visitor_daily_usage
            WHERE visitor_id = ? AND usage_date = ?
            """,
            (visitor_id, usage_date),
        ).fetchone()

        global_row = conn.execute(
            """
            SELECT request_count
            FROM global_daily_usage
            WHERE usage_date = ?
            """,
            (usage_date,),
        ).fetchone()

    visitor_count = visitor_row["request_count"] if visitor_row else 0
    global_count = global_row["request_count"] if global_row else 0

    return {
        "remaining": max(0, visitor_limit - visitor_count),
        "limit": visitor_limit,
        "available": global_count < global_limit,
    }
