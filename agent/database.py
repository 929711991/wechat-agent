"""SQLite data layer for wechat-agent.

Three core tables: message, reply_task, conversation.
WAL mode, foreign_keys, busy_timeout, NORMAL synchronous.
All queries use parameterized SQL.
No long-held transactions during model/WeChat operations.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Generator, Iterator, Mapping

from agent.models import (
    Action,
    ConversationState,
    Direction,
    Message,
    MessageType,
    ModelOutput,
    ReplyTask,
    RiskLevel,
    TaskStatus,
)

_local = threading.local()


def get_conn(db_path: str | Path) -> sqlite3.Connection:
    """Get a thread-local connection."""
    if not hasattr(_local, "conn") or _local.conn is None:
        conn = sqlite3.connect(
            str(db_path),
            check_same_thread=False,
            timeout=30.0,
            isolation_level=None,
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-64000")  # 64MB
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        _local.conn = conn
    return _local.conn


def close_conn() -> None:
    if hasattr(_local, "conn") and _local.conn is not None:
        try:
            _local.conn.close()
        except Exception:
            pass
        _local.conn = None


@contextmanager
def get_db(db_path: str | Path) -> Generator[sqlite3.Connection, None, None]:
    """Context manager for short-lived transactions."""
    conn = get_conn(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def init_db(db_path: str | Path) -> None:
    """Initialize database schema. Safe to call multiple times."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = get_conn(path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS message (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            message_key     TEXT NOT NULL,
            boot_id         TEXT NOT NULL,
            chat_name       TEXT NOT NULL,
            sender_name     TEXT NOT NULL,
            message_type    TEXT NOT NULL,
            content         TEXT NOT NULL,
            direction       TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'received',
            message_time    TEXT,
            received_at     TEXT NOT NULL,
            created_at      TEXT NOT NULL,
            UNIQUE(boot_id, message_key)
        );

        CREATE TABLE IF NOT EXISTS reply_task (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            message_keys      TEXT NOT NULL,
            chat_name         TEXT NOT NULL,
            contact_mode      TEXT NOT NULL,
            merged_content    TEXT NOT NULL,
            action            TEXT NOT NULL,
            risk_level        TEXT,
            confidence        REAL,
            intent            TEXT,
            reply_text        TEXT,
            reason_code       TEXT,
            status            TEXT NOT NULL DEFAULT 'PENDING',
            analysis_started_at TEXT,
            analyzed_at       TEXT,
            sent_at           TEXT,
            retry_count       INTEGER NOT NULL DEFAULT 0,
            error_message     TEXT NOT NULL DEFAULT '',
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversation (
            chat_name              TEXT PRIMARY KEY,
            last_received_at       TEXT,
            last_human_reply_at    TEXT,
            last_auto_reply_at     TEXT,
            human_takeover_until   TEXT,
            cooldown_until         TEXT,
            updated_at             TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS boot (
            boot_id              TEXT PRIMARY KEY,
            started_at           TEXT NOT NULL,
            baseline_message_key TEXT,
            baseline_message_time TEXT,
            created_at           TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS listener_checkpoint (
            chat_name            TEXT PRIMARY KEY,
            snapshots_json       TEXT NOT NULL,
            seen_counts_json     TEXT NOT NULL,
            session_marker       TEXT NOT NULL DEFAULT '',
            updated_at           TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_message_chat     ON message(chat_name);
        CREATE INDEX IF NOT EXISTS idx_message_received  ON message(received_at);
        CREATE INDEX IF NOT EXISTS idx_message_key       ON message(message_key);
        CREATE INDEX IF NOT EXISTS idx_task_chat         ON reply_task(chat_name);
        CREATE INDEX IF NOT EXISTS idx_task_status       ON reply_task(status);
        CREATE INDEX IF NOT EXISTS idx_task_created      ON reply_task(created_at);
    """)
    conn.commit()


# ── Message CRUD ──────────────────────────────────────────────────────

_MESSAGE_INSERT = """
    INSERT OR IGNORE INTO message
        (message_key, boot_id, chat_name, sender_name, message_type, content,
         direction, status, message_time, received_at, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def insert_message(conn: sqlite3.Connection, msg: Message) -> bool:
    """Insert message. Returns True if inserted, False if duplicate."""
    cursor = conn.execute(
        _MESSAGE_INSERT,
        (
            msg.message_key,
            msg.boot_id,
            msg.chat_name,
            msg.sender_name,
            msg.message_type.value,
            msg.content,
            msg.direction.value,
            msg.status,
            msg.message_time.isoformat() if msg.message_time else None,
            msg.received_at.isoformat(),
            msg.created_at.isoformat(),
        ),
    )
    return cursor.rowcount > 0


def save_listener_checkpoint(
    conn: sqlite3.Connection,
    chat_name: str,
    snapshots: list[str],
    seen_counts: Mapping[str, int],
    session_marker: str,
) -> None:
    """Persist a chat-tail checkpoint so restarts do not lose the delta."""
    conn.execute(
        """INSERT INTO listener_checkpoint
            (chat_name, snapshots_json, seen_counts_json, session_marker, updated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(chat_name) DO UPDATE SET
             snapshots_json = excluded.snapshots_json,
             seen_counts_json = excluded.seen_counts_json,
             session_marker = excluded.session_marker,
             updated_at = excluded.updated_at
        """,
        (
            chat_name,
            json.dumps(snapshots, ensure_ascii=False),
            json.dumps(dict(seen_counts), ensure_ascii=False),
            session_marker,
            datetime.utcnow().isoformat(),
        ),
    )


def load_listener_checkpoint(
    conn: sqlite3.Connection,
    chat_name: str,
) -> tuple[list[str], dict[str, int], str] | None:
    """Return a validated listener checkpoint, or None if none is available."""
    row = conn.execute(
        """SELECT snapshots_json, seen_counts_json, session_marker
           FROM listener_checkpoint WHERE chat_name = ?""",
        (chat_name,),
    ).fetchone()
    if row is None:
        return None

    try:
        snapshots = json.loads(row["snapshots_json"])
        seen_counts = json.loads(row["seen_counts_json"])
        if not isinstance(snapshots, list) or not isinstance(seen_counts, dict):
            return None
        if not all(isinstance(item, str) for item in snapshots):
            return None
        normalized_counts = {
            str(key): int(value)
            for key, value in seen_counts.items()
            if int(value) > 0
        }
    except (TypeError, ValueError, json.JSONDecodeError):
        return None

    return snapshots, normalized_counts, str(row["session_marker"] or "")


def get_messages_since(
    conn: sqlite3.Connection,
    chat_name: str,
    since: datetime,
    limit: int = 50,
) -> list[Message]:
    """Get messages for a chat since a given time."""
    rows = conn.execute(
        "SELECT * FROM message WHERE chat_name = ? AND received_at > ? ORDER BY received_at ASC LIMIT ?",
        (chat_name, since.isoformat(), limit),
    ).fetchall()
    return [_row_to_message(r) for r in rows]


def get_recent_messages(
    conn: sqlite3.Connection,
    chat_name: str,
    limit: int = 20,
) -> list[Message]:
    """Get recent messages for a chat."""
    rows = conn.execute(
        "SELECT * FROM message WHERE chat_name = ? ORDER BY received_at DESC LIMIT ?",
        (chat_name, limit),
    ).fetchall()
    return list(reversed([_row_to_message(r) for r in rows]))


def _row_to_message(row: sqlite3.Row) -> Message:
    return Message(
        message_key=row["message_key"],
        boot_id=row["boot_id"],
        chat_name=row["chat_name"],
        sender_name=row["sender_name"],
        message_type=MessageType(row["message_type"]),
        content=row["content"],
        direction=Direction(row["direction"]),
        status=row["status"],
        message_time=datetime.fromisoformat(row["message_time"]) if row["message_time"] else None,
        received_at=datetime.fromisoformat(row["received_at"]),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


# ── Reply Task CRUD ───────────────────────────────────────────────────

_TASK_INSERT = """
    INSERT INTO reply_task
        (message_keys, chat_name, contact_mode, merged_content, action,
         risk_level, confidence, intent, reply_text, reason_code, status,
         analysis_started_at, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def create_reply_task(conn: sqlite3.Connection, task: ReplyTask) -> int:
    """Create a new reply task. Returns the new task ID."""
    now = datetime.utcnow().isoformat()
    cursor = conn.execute(
        _TASK_INSERT,
        (
            json.dumps(task.message_keys) if isinstance(task.message_keys, list) else task.message_keys,
            task.chat_name,
            task.contact_mode,
            task.merged_content,
            task.action.value,
            task.risk_level.value if task.risk_level else None,
            task.confidence,
            task.intent,
            task.reply_text,
            task.reason_code,
            task.status.value,
            task.analysis_started_at.isoformat() if task.analysis_started_at else None,
            now,
            now,
        ),
    )
    return cursor.lastrowid


def update_task_status(
    conn: sqlite3.Connection,
    task_id: int,
    status: TaskStatus,
    **kwargs: Any,
) -> None:
    """Update task status and optional fields."""
    sets = ["status = ?", "updated_at = ?"]
    params: list[Any] = [status.value, datetime.utcnow().isoformat()]

    field_map = {
        "action": "action",
        "risk_level": "risk_level",
        "confidence": "confidence",
        "intent": "intent",
        "reply_text": "reply_text",
        "reason_code": "reason_code",
        "error_message": "error_message",
        "retry_count": "retry_count",
        "sent_at": "sent_at",
        "analyzed_at": "analyzed_at",
        "analysis_started_at": "analysis_started_at",
    }
    for key, col in field_map.items():
        if key in kwargs:
            val = kwargs[key]
            if isinstance(val, datetime):
                val = val.isoformat()
            elif isinstance(val, (Action, RiskLevel, TaskStatus)):
                val = val.value
            sets.append(f"{col} = ?")
            params.append(val)

    params.append(task_id)
    conn.execute(f"UPDATE reply_task SET {', '.join(sets)} WHERE id = ?", params)


def get_pending_tasks(conn: sqlite3.Connection, limit: int = 50) -> list[ReplyTask]:
    """Get new tasks that need model analysis."""
    rows = conn.execute(
        """SELECT * FROM reply_task WHERE status = ?
           ORDER BY created_at ASC LIMIT ?""",
        (TaskStatus.PENDING.value, limit),
    ).fetchall()
    return [_row_to_task(r) for r in rows]


def get_recoverable_tasks(conn: sqlite3.Connection, limit: int = 200) -> list[ReplyTask]:
    """Get interrupted tasks that require startup recovery."""
    rows = conn.execute(
        """SELECT * FROM reply_task
           WHERE status IN (?, ?, ?, ?)
           ORDER BY created_at ASC LIMIT ?""",
        (
            TaskStatus.ANALYZING.value,
            TaskStatus.WAITING_SEND.value,
            TaskStatus.SENDING.value,
            TaskStatus.VERIFYING.value,
            limit,
        ),
    ).fetchall()
    return [_row_to_task(r) for r in rows]


def get_task_by_id(conn: sqlite3.Connection, task_id: int) -> ReplyTask | None:
    row = conn.execute("SELECT * FROM reply_task WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    return _row_to_task(row)


def _row_to_task(row: sqlite3.Row) -> ReplyTask:
    def _parse_enum(val, enum_cls):
        if val is None:
            return None
        try:
            return enum_cls(val)
        except ValueError:
            return None

    def _parse_dt(val):
        if val is None:
            return None
        try:
            return datetime.fromisoformat(val)
        except (ValueError, TypeError):
            return None

    return ReplyTask(
        id=row["id"],
        message_keys=row["message_keys"],
        chat_name=row["chat_name"],
        contact_mode=row["contact_mode"],
        merged_content=row["merged_content"],
        action=Action(row["action"]),
        risk_level=_parse_enum(row["risk_level"], RiskLevel),
        confidence=row["confidence"],
        intent=row["intent"] or "",
        reply_text=row["reply_text"] or "",
        reason_code=row["reason_code"] or "",
        status=TaskStatus(row["status"]),
        analysis_started_at=_parse_dt(row["analysis_started_at"]),
        analyzed_at=_parse_dt(row["analyzed_at"]),
        sent_at=_parse_dt(row["sent_at"]),
        retry_count=row["retry_count"] or 0,
        error_message=row["error_message"] or "",
        created_at=_parse_dt(row["created_at"]) or datetime.utcnow(),
        updated_at=_parse_dt(row["updated_at"]) or datetime.utcnow(),
    )


# ── Conversation CRUD ─────────────────────────────────────────────────

def get_conversation(conn: sqlite3.Connection, chat_name: str) -> ConversationState | None:
    row = conn.execute(
        "SELECT * FROM conversation WHERE chat_name = ?", (chat_name,)
    ).fetchone()
    if row is None:
        return None

    def _parse_dt(val):
        if val is None:
            return None
        try:
            return datetime.fromisoformat(val)
        except (ValueError, TypeError):
            return None

    return ConversationState(
        chat_name=row["chat_name"],
        last_received_at=_parse_dt(row["last_received_at"]),
        last_human_reply_at=_parse_dt(row["last_human_reply_at"]),
        last_auto_reply_at=_parse_dt(row["last_auto_reply_at"]),
        human_takeover_until=_parse_dt(row["human_takeover_until"]),
        cooldown_until=_parse_dt(row["cooldown_until"]),
        updated_at=_parse_dt(row["updated_at"]) or datetime.utcnow(),
    )


def upsert_conversation(conn: sqlite3.Connection, state: ConversationState) -> None:
    now = datetime.utcnow().isoformat()
    conn.execute(
        """INSERT INTO conversation
            (chat_name, last_received_at, last_human_reply_at, last_auto_reply_at,
             human_takeover_until, cooldown_until, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(chat_name) DO UPDATE SET
            last_received_at   = excluded.last_received_at,
            last_human_reply_at = excluded.last_human_reply_at,
            last_auto_reply_at  = excluded.last_auto_reply_at,
            human_takeover_until = excluded.human_takeover_until,
            cooldown_until      = excluded.cooldown_until,
            updated_at          = excluded.updated_at
        """,
        (
            state.chat_name,
            state.last_received_at.isoformat() if state.last_received_at else None,
            state.last_human_reply_at.isoformat() if state.last_human_reply_at else None,
            state.last_auto_reply_at.isoformat() if state.last_auto_reply_at else None,
            state.human_takeover_until.isoformat() if state.human_takeover_until else None,
            state.cooldown_until.isoformat() if state.cooldown_until else None,
            now,
        ),
    )


def get_all_conversations(conn: sqlite3.Connection) -> list[ConversationState]:
    rows = conn.execute("SELECT * FROM conversation").fetchall()
    results = []
    for row in rows:
        def _parse_dt(val):
            if val is None:
                return None
            try:
                return datetime.fromisoformat(val)
            except (ValueError, TypeError):
                return None
        results.append(ConversationState(
            chat_name=row["chat_name"],
            last_received_at=_parse_dt(row["last_received_at"]),
            last_human_reply_at=_parse_dt(row["last_human_reply_at"]),
            last_auto_reply_at=_parse_dt(row["last_auto_reply_at"]),
            human_takeover_until=_parse_dt(row["human_takeover_until"]),
            cooldown_until=_parse_dt(row["cooldown_until"]),
            updated_at=_parse_dt(row["updated_at"]) or datetime.utcnow(),
        ))
    return results


# ── Boot CRUD ─────────────────────────────────────────────────────────

def save_boot(conn: sqlite3.Connection, boot_id: str, started_at: datetime) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO boot (boot_id, started_at, created_at) VALUES (?, ?, ?)",
        (boot_id, started_at.isoformat(), datetime.utcnow().isoformat()),
    )


def get_latest_boot(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT * FROM boot ORDER BY started_at DESC LIMIT 1").fetchone()
    if row is None:
        return None
    return dict(row)


# ── Backup ─────────────────────────────────────────────────────────────

def backup_database(db_path: str | Path, backup_path: str | Path) -> None:
    """Create a consistent SQLite backup using the backup API."""
    src = sqlite3.connect(str(db_path))
    dst = sqlite3.connect(str(backup_path))
    dst.execute("PRAGMA journal_mode=WAL")
    dst.execute("PRAGMA foreign_keys=ON")
    src.backup(dst)
    dst.close()
    src.close()


def vacuum_db(conn: sqlite3.Connection) -> None:
    """Reclaim space after deletions."""
    conn.execute("VACUUM")
    conn.execute("PRAGMA incremental_vacuum")
