#!/usr/bin/env python3
"""PreCompact hook — posts a status message to chat when compaction starts.

Reads channel/thread from metadata.json and appends a notice directly to the
chat store with stdlib sqlite3 only, so the hook stays dependency-free and
runs in the sandboxed workspace where the project package isn't importable.
Best-effort: any failure exits cleanly without blocking compaction.
"""

import json
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime

sys.stdin.read()  # drain stdin per hook protocol

workspace = os.environ.get("WORKSPACE_PATH", "")
store = os.environ.get("CHAT_STORE_PATH", "")
if not workspace or not store or not os.path.exists(store):
    sys.exit(0)

meta_path = os.path.join(workspace, "metadata.json")
try:
    with open(meta_path) as f:
        meta = json.load(f)
except (OSError, json.JSONDecodeError):
    sys.exit(0)

channel = meta.get("stream", "")
thread = meta.get("topic", "")
stype = meta.get("session_type", "")

# DM sessions and missing channel/thread — skip.
if not channel or not thread or stype == "scheduled_dm":
    sys.exit(0)

# Format timestamp in the configured timezone (or UTC).
try:
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo(os.environ.get("DISPLAY_TIMEZONE") or "UTC"))
except (ImportError, KeyError):
    now = datetime.now(UTC)
time_str = now.strftime("%H:%M")

session_id = meta.get("session_id", "")
dash_url = meta.get("dashboard_url", "")
trace = (
    f"[[gear]]({dash_url}/?session={session_id}) [`{time_str}`]"
    if dash_url and session_id
    else f"[gear] [`{time_str}`]"
)
content = f"{trace} Compacting context…"

bot_email = os.environ.get("CHAT_BOT_EMAIL", "maestro@local")

try:
    conn = sqlite3.connect(store, timeout=5.0)
    conn.execute("PRAGMA busy_timeout=5000")
    row = conn.execute("SELECT user_id FROM users WHERE email = ?", (bot_email,)).fetchone()
    chan = conn.execute("SELECT channel_id FROM channels WHERE name = ?", (channel,)).fetchone()
    if row and chan:
        cur = conn.execute(
            "INSERT INTO messages (channel_id, thread, sender_id, content, timestamp, mentions) "
            "VALUES (?, ?, ?, ?, ?, '[]')",
            (chan[0], thread, row[0], content, int(time.time())),
        )
        conn.execute("INSERT INTO events (kind, message_id) VALUES ('message', ?)", (cur.lastrowid,))
        conn.commit()
    conn.close()
except sqlite3.Error:
    pass  # best-effort — never block compaction

sys.exit(0)
