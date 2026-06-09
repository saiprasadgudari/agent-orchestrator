"""Shared message cache for push-only platforms.

Some platforms (Telegram, generic webhooks, the Teams Bot Framework) deliver
messages to the bot but offer no general "fetch channel history" API. Those
adapters mirror every message they see into this small SQLite-backed cache so
``history()`` and ``message()`` still work — and work across processes (the
listener and each per-session MCP server share one store file).

The cache hands out the integer message id the orchestrator uses, so adapters
that rely on it don't need a separate :mod:`lib.chat.idmap` entry.
"""

from __future__ import annotations

import json
import sqlite3

from lib.chat import backend
from lib.chat.types import Message

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cached_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    native_id    TEXT NOT NULL,
    channel      TEXT NOT NULL,
    thread       TEXT NOT NULL DEFAULT '',
    channel_id   INTEGER NOT NULL DEFAULT 0,
    sender_id    INTEGER NOT NULL DEFAULT 0,
    sender_name  TEXT NOT NULL DEFAULT '',
    sender_email TEXT NOT NULL DEFAULT '',
    text         TEXT NOT NULL DEFAULT '',
    ts           REAL NOT NULL DEFAULT 0,
    mentions     TEXT NOT NULL DEFAULT '[]',
    UNIQUE (channel, native_id)
);
CREATE INDEX IF NOT EXISTS idx_cached_channel_thread ON cached_messages(channel, thread, id);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(backend.store_path()), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(_SCHEMA)
    return conn


def _row_to_message(r: sqlite3.Row) -> Message:
    return Message(
        id=r["id"],
        channel=r["channel"],
        thread=r["thread"],
        sender_id=r["sender_id"],
        sender_name=r["sender_name"],
        sender_email=r["sender_email"],
        text=r["text"],
        ts=r["ts"],
        channel_id=r["channel_id"],
        mentions=json.loads(r["mentions"]),
    )


def store(
    *,
    native_id: str,
    channel: str,
    thread: str,
    sender_id: int,
    sender_name: str,
    text: str,
    ts: float,
    channel_id: int = 0,
    sender_email: str = "",
    mentions: list[int] | None = None,
) -> Message:
    """Insert (or fetch existing) a cached message; returns it with its int id."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM cached_messages WHERE channel = ? AND native_id = ?",
            (channel, native_id),
        ).fetchone()
        if row:
            return _row_to_message(row)
        cur = conn.execute(
            "INSERT INTO cached_messages "
            "(native_id, channel, thread, channel_id, sender_id, sender_name, "
            " sender_email, text, ts, mentions) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                native_id, channel, thread, channel_id, sender_id, sender_name,
                sender_email, text, ts, json.dumps(mentions or []),
            ),
        )
        conn.commit()
        return _row_to_message(
            conn.execute("SELECT * FROM cached_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        )
    finally:
        conn.close()


def get(message_id: int) -> Message | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM cached_messages WHERE id = ?", (message_id,)).fetchone()
        return _row_to_message(row) if row else None
    finally:
        conn.close()


def native_id(message_id: int) -> tuple[str, str] | None:
    """Return ``(channel, native_id)`` for a cached message id (for reactions)."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT channel, native_id FROM cached_messages WHERE id = ?", (message_id,)
        ).fetchone()
        return (row["channel"], row["native_id"]) if row else None
    finally:
        conn.close()


def recent(
    channel: str, thread: str | None = None, *, limit: int = 50, after: int | None = None
) -> list[Message]:
    conn = _connect()
    try:
        clauses, params = ["channel = ?"], [channel]
        if thread is not None:
            clauses.append("thread = ?")
            params.append(thread)
        if after is not None:
            clauses.append("id > ?")
            params.append(after)
        where = " AND ".join(clauses)
        rows = conn.execute(
            f"SELECT * FROM cached_messages WHERE {where} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return [_row_to_message(r) for r in reversed(rows)]
    finally:
        conn.close()
