"""Stable integer ids for platforms that use string message ids.

Slack identifies messages by ``ts`` and Discord by snowflake strings, but the
orchestrator addresses messages by integer id everywhere (trigger ids in env
vars, reactions, the session-history DB). This module hands out a stable
``int`` per ``(channel, native_id)`` pair and resolves it back, backed by the
shared chat store so the listener and each per-session MCP process agree on
the same ids.
"""

from __future__ import annotations

import sqlite3

from lib.chat import backend

_SCHEMA = """
CREATE TABLE IF NOT EXISTS platform_messages (
    int_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    channel    TEXT NOT NULL,
    native_id  TEXT NOT NULL,
    UNIQUE (channel, native_id)
);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(backend.store_path()), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(_SCHEMA)
    return conn


def intern(channel: str, native_id: str) -> int:
    """Return a stable int id for *(channel, native_id)*, creating it if new."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT int_id FROM platform_messages WHERE channel = ? AND native_id = ?",
            (channel, native_id),
        ).fetchone()
        if row:
            return row["int_id"]
        cur = conn.execute(
            "INSERT INTO platform_messages (channel, native_id) VALUES (?, ?)",
            (channel, native_id),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def resolve(int_id: int) -> tuple[str, str] | None:
    """Return the ``(channel, native_id)`` for an int id, or ``None``."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT channel, native_id FROM platform_messages WHERE int_id = ?", (int_id,)
        ).fetchone()
        return (row["channel"], row["native_id"]) if row else None
    finally:
        conn.close()
