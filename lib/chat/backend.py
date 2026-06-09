"""Local chat store — the reference backend for the chat layer.

A small SQLite-backed message store that models the handful of chat
concepts the orchestrator relies on: users, channels, threads, messages,
reactions, and an append-only event log used for long-poll delivery. It is
shared across processes (the daemon and each per-session MCP server) via a
single WAL-mode database file, so plain file-level access is the only IPC
required.

Message dicts use generic, platform-neutral field names (``channel``,
``thread``, ``sender_email``, …). The daemon-side client adapts them to the
shape the rest of the codebase expects.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_STORE_PATH = "./data/chat.db"

# Role codes follow a coarse owner→guest ladder; only the guest tier is
# load-bearing (guests are blocked from spawning sessions unless whitelisted).
ROLE_OWNER = 100
ROLE_MEMBER = 400
ROLE_GUEST = 600


def store_path() -> Path:
    """Resolve the chat store path from the environment, with a default."""
    return Path(os.environ.get("CHAT_STORE_PATH", DEFAULT_STORE_PATH)).expanduser()


def _connect() -> sqlite3.Connection:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    email      TEXT UNIQUE NOT NULL,
    full_name  TEXT NOT NULL,
    role       INTEGER NOT NULL DEFAULT 400
);
CREATE TABLE IF NOT EXISTS channels (
    channel_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT UNIQUE NOT NULL,
    invite_only  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS channel_members (
    channel_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    PRIMARY KEY (channel_id, user_id)
);
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id  INTEGER NOT NULL,
    thread      TEXT NOT NULL DEFAULT '',
    sender_id   INTEGER NOT NULL,
    content     TEXT NOT NULL,
    timestamp   INTEGER NOT NULL,
    mentions    TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS reactions (
    message_id  INTEGER NOT NULL,
    emoji_name  TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    PRIMARY KEY (message_id, emoji_name, user_id)
);
CREATE TABLE IF NOT EXISTS events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    message_id  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_messages_channel_thread ON messages(channel_id, thread, id);
"""


def init_store() -> None:
    """Create the schema if needed. Idempotent."""
    conn = _connect()
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()


# ── Users ────────────────────────────────────────────────────────────


def ensure_user(email: str, full_name: str | None = None, role: int = ROLE_MEMBER) -> int:
    """Return the user_id for *email*, creating the row on first sight."""
    conn = _connect()
    try:
        row = conn.execute("SELECT user_id FROM users WHERE email = ?", (email,)).fetchone()
        if row:
            return row["user_id"]
        cur = conn.execute(
            "INSERT INTO users (email, full_name, role) VALUES (?, ?, ?)",
            (email, full_name or email.split("@")[0], role),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_user(user_id: int) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_users() -> list[dict[str, Any]]:
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM users ORDER BY user_id")]
    finally:
        conn.close()


# ── Channels ─────────────────────────────────────────────────────────


def ensure_channel(name: str, invite_only: bool = False) -> int:
    conn = _connect()
    try:
        row = conn.execute("SELECT channel_id FROM channels WHERE name = ?", (name,)).fetchone()
        if row:
            return row["channel_id"]
        cur = conn.execute(
            "INSERT INTO channels (name, invite_only) VALUES (?, ?)",
            (name, 1 if invite_only else 0),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_channel(channel_id: int) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM channels WHERE channel_id = ?", (channel_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_channels() -> list[dict[str, Any]]:
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM channels ORDER BY name")]
    finally:
        conn.close()


def list_channel_members(channel_id: int) -> list[int]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT user_id FROM channel_members WHERE channel_id = ?", (channel_id,)
        )
        return [r["user_id"] for r in rows]
    finally:
        conn.close()


def list_threads(channel_id: int) -> list[str]:
    """Distinct thread names in a channel, most-recent first."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT thread, MAX(id) AS last FROM messages WHERE channel_id = ? "
            "GROUP BY thread ORDER BY last DESC",
            (channel_id,),
        )
        return [r["thread"] for r in rows]
    finally:
        conn.close()


# ── Messages ─────────────────────────────────────────────────────────


def _message_row_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    channel = conn.execute(
        "SELECT name FROM channels WHERE channel_id = ?", (row["channel_id"],)
    ).fetchone()
    sender = conn.execute(
        "SELECT email, full_name FROM users WHERE user_id = ?", (row["sender_id"],)
    ).fetchone()
    reactions = [
        dict(r)
        for r in conn.execute(
            "SELECT emoji_name, user_id FROM reactions WHERE message_id = ?", (row["id"],)
        )
    ]
    return {
        "id": row["id"],
        "channel_id": row["channel_id"],
        "channel": channel["name"] if channel else "",
        "thread": row["thread"],
        "sender_id": row["sender_id"],
        "sender_email": sender["email"] if sender else "",
        "sender_full_name": sender["full_name"] if sender else "",
        "content": row["content"],
        "timestamp": row["timestamp"],
        "mentions": json.loads(row["mentions"]),
        "reactions": reactions,
    }


def add_message(
    channel: str,
    thread: str,
    sender_email: str,
    content: str,
    sender_name: str | None = None,
    mentions: list[int] | None = None,
) -> dict[str, Any]:
    """Append a message and emit a ``message`` event. Returns the message dict."""
    conn = _connect()
    try:
        channel_row = conn.execute(
            "SELECT channel_id FROM channels WHERE name = ?", (channel,)
        ).fetchone()
        channel_id = channel_row["channel_id"] if channel_row else ensure_channel(channel)
        sender_row = conn.execute(
            "SELECT user_id FROM users WHERE email = ?", (sender_email,)
        ).fetchone()
        sender_id = sender_row["user_id"] if sender_row else ensure_user(sender_email, sender_name)
        cur = conn.execute(
            "INSERT INTO messages (channel_id, thread, sender_id, content, timestamp, mentions) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (channel_id, thread, sender_id, content, int(time.time()), json.dumps(mentions or [])),
        )
        message_id = cur.lastrowid
        conn.execute("INSERT INTO events (kind, message_id) VALUES ('message', ?)", (message_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return _message_row_to_dict(conn, row)
    finally:
        conn.close()


def get_message(message_id: int) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return _message_row_to_dict(conn, row) if row else None
    finally:
        conn.close()


def get_messages(
    channel: str | None = None,
    thread: str | None = None,
    anchor: int = 0,
    num_before: int = 0,
    num_after: int = 100,
) -> list[dict[str, Any]]:
    """Fetch messages around *anchor*, optionally narrowed to a channel/thread.

    ``anchor`` is a message id; ``num_before``/``num_after`` bound the window.
    Results are returned in ascending id order.
    """
    conn = _connect()
    try:
        clauses, params = [], []
        if channel is not None:
            clauses.append("channel_id = (SELECT channel_id FROM channels WHERE name = ?)")
            params.append(channel)
        if thread is not None:
            clauses.append("thread = ?")
            params.append(thread)
        where = (" AND ".join(clauses)) or "1=1"

        out: list[sqlite3.Row] = []
        if num_after:
            after_params = [*params]
            after_clause = where
            if anchor:
                after_clause += " AND id >= ?"
                after_params.append(anchor)
            out.extend(
                conn.execute(
                    f"SELECT * FROM messages WHERE {after_clause} ORDER BY id ASC LIMIT ?",
                    (*after_params, num_after),
                )
            )
        if num_before and anchor:
            before = conn.execute(
                f"SELECT * FROM messages WHERE {where} AND id < ? ORDER BY id DESC LIMIT ?",
                (*params, anchor, num_before),
            ).fetchall()
            out = list(reversed(before)) + out
        # De-dupe while preserving order (anchor message can appear in both halves).
        seen, deduped = set(), []
        for row in sorted(out, key=lambda r: r["id"]):
            if row["id"] not in seen:
                seen.add(row["id"])
                deduped.append(row)
        return [_message_row_to_dict(conn, r) for r in deduped]
    finally:
        conn.close()


def latest_message_id(channel: str | None = None, thread: str | None = None) -> int:
    conn = _connect()
    try:
        clauses, params = [], []
        if channel is not None:
            clauses.append("channel_id = (SELECT channel_id FROM channels WHERE name = ?)")
            params.append(channel)
        if thread is not None:
            clauses.append("thread = ?")
            params.append(thread)
        where = (" AND ".join(clauses)) or "1=1"
        row = conn.execute(f"SELECT MAX(id) AS m FROM messages WHERE {where}", params).fetchone()
        return row["m"] or 0
    finally:
        conn.close()


# ── Reactions ────────────────────────────────────────────────────────


def add_reaction(message_id: int, emoji_name: str, user_id: int) -> None:
    conn = _connect()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO reactions (message_id, emoji_name, user_id) VALUES (?, ?, ?)",
            (message_id, emoji_name, user_id),
        )
        conn.commit()
    finally:
        conn.close()


def remove_reaction(message_id: int, emoji_name: str, user_id: int) -> None:
    conn = _connect()
    try:
        conn.execute(
            "DELETE FROM reactions WHERE message_id = ? AND emoji_name = ? AND user_id = ?",
            (message_id, emoji_name, user_id),
        )
        conn.commit()
    finally:
        conn.close()


# ── Event log (long-poll delivery) ─────────────────────────────────────


def max_event_id() -> int:
    conn = _connect()
    try:
        row = conn.execute("SELECT MAX(event_id) AS m FROM events").fetchone()
        return row["m"] or 0
    finally:
        conn.close()


def events_since(after_event_id: int) -> list[dict[str, Any]]:
    """Return message events with event_id greater than *after_event_id*."""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT event_id, message_id FROM events WHERE event_id > ? ORDER BY event_id ASC",
            (after_event_id,),
        ).fetchall()
        out = []
        for r in rows:
            msg_row = conn.execute(
                "SELECT * FROM messages WHERE id = ?", (r["message_id"],)
            ).fetchone()
            if msg_row:
                out.append(
                    {"event_id": r["event_id"], "message": _message_row_to_dict(conn, msg_row)}
                )
        return out
    finally:
        conn.close()
