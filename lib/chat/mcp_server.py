"""Agent-side chat MCP server.

Exposes chat tools to a spawned session over MCP: join a thread, post
replies, react, fetch history, wait for follow-ups, and close out. It talks to
the same :class:`ChatAdapter` the daemon uses, so a session holds a real
conversation on whichever platform is configured (local, Slack, Discord, …).

Per-session state (active channel/thread, last-seen message) is process-local
and seeded from environment variables the orchestrator sets at spawn time:

    SESSION_CHANNEL / SESSION_THREAD  - auto-join target (skip set_context())
    TRIGGER_MESSAGE_ID                - message that triggered the session
    SESSION_USER_EMAIL                - triggering user
    SESSION_ID / DASHBOARD_BASE_URL   - build the trace-link message prefix
    WORKSPACE_PATH                    - where exit/interrupt markers are written
    CHAT_STORE_PATH / CHAT_BACKEND    - which chat backend to connect to

Usage:
    python -m lib.chat.mcp_server
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from lib.chat import format_messages, get_adapter

mcp = FastMCP("chat")

_adapter = get_adapter()

# ── Per-session state ────────────────────────────────────────────────

_state: dict[str, Any] = {
    "channel": os.environ.get("SESSION_CHANNEL", ""),
    "thread": os.environ.get("SESSION_THREAD", ""),
    "last_seen": int(os.environ.get("TRIGGER_MESSAGE_ID", "0") or "0"),
    "user_email": os.environ.get("SESSION_USER_EMAIL", ""),
}

_workspace = Path(os.environ.get("WORKSPACE_PATH", "."))

# ── First-message trace-link prefix ──────────────────────────────────

_session_id = os.environ.get("SESSION_ID", "")
_dashboard_url = os.environ.get("DASHBOARD_BASE_URL", "")
_prefix = ""
if _session_id and _dashboard_url:
    _prefix = f"[[trace]]({_dashboard_url.rstrip('/')}/?session={_session_id})"
_BLOCK_START = re.compile(r"\s*(\||```|~~~|#{1,6}\s|[-*+]\s|\d+\.\s|>\s|<)")
_prefix_used = False


def _with_prefix(text: str) -> str:
    global _prefix_used
    if not _prefix or _prefix_used:
        return text
    _prefix_used = True
    sep = "\n\n" if _BLOCK_START.match(text) else " "
    return f"{_prefix}{sep}{text}"


def _record_sent(message_id: int) -> None:
    try:
        (_workspace / ".last_sent_message_id").write_text(str(message_id))
    except OSError:
        pass


def _channel_id_for(name: str) -> int | None:
    for c in _adapter.channels():
        if c.name == name:
            return c.id
    return None


# ── Tools ────────────────────────────────────────────────────────────


@mcp.tool()
def set_context(channel: str, thread: str, num_messages: int = 20) -> str:
    """Join a conversation and return its recent history."""
    _state["channel"] = channel
    _state["thread"] = thread
    messages = _adapter.history(channel, thread, limit=num_messages)
    if messages:
        _state["last_seen"] = messages[-1].id
    return (
        f"Joined #{channel} > {thread}. Recent messages:\n{format_messages(messages)}"
        if messages
        else f"Joined #{channel} > {thread}. No prior messages."
    )


@mcp.tool()
def reply(content: str) -> str:
    """Post a message to the active channel/thread."""
    if not _state["channel"]:
        return "Error: no active context. Call set_context(channel, thread) first."
    mid = _adapter.post(_state["channel"], _state["thread"], _with_prefix(content))
    _record_sent(mid)
    _state["last_seen"] = mid
    return f"Posted to #{_state['channel']} > {_state['thread']} (id={mid})."


@mcp.tool()
def send_message(channel: str, thread: str, content: str) -> str:
    """Post a message to an arbitrary channel/thread (not just the active one)."""
    mid = _adapter.post(channel, thread, _with_prefix(content))
    _record_sent(mid)
    return f"Posted to #{channel} > {thread} (id={mid})."


@mcp.tool()
def send_direct_message(recipients: list[str], content: str) -> str:
    """Send a direct message to one or more users."""
    _record_sent(_adapter.dm(recipients, _with_prefix(content)))
    return f"Sent direct message to {', '.join(recipients)}."


@mcp.tool()
def add_reaction(message_id: int, emoji_name: str) -> str:
    """Add an emoji reaction to a message."""
    _adapter.react(message_id, emoji_name)
    return f"Reacted :{emoji_name}: on message {message_id}."


@mcp.tool()
def remove_reaction(message_id: int, emoji_name: str) -> str:
    """Remove an emoji reaction from a message."""
    _adapter.unreact(message_id, emoji_name)
    return f"Removed :{emoji_name}: from message {message_id}."


@mcp.tool()
def get_messages(num_messages: int = 20, channel: str = "", thread: str = "") -> str:
    """Fetch recent messages from a thread (defaults to the active one)."""
    messages = _adapter.history(
        channel or _state["channel"], thread or _state["thread"], limit=num_messages
    )
    return format_messages(messages) or "No messages."


@mcp.tool()
def get_message_by_id(message_id: int) -> str:
    """Fetch a single message by id."""
    msg = _adapter.message(message_id)
    return format_messages([msg]) if msg else f"No message with id {message_id}."


@mcp.tool()
def listen(timeout_hours: float = 1.0) -> str:
    """Wait for the next message in the active thread (or a queued task)."""
    if not _state["channel"]:
        return "Error: no active context. Call set_context(channel, thread) first."
    interrupt_file = _workspace / ".listen_interrupt"
    deadline = time.time() + timeout_hours * 3600
    while time.time() < deadline:
        if interrupt_file.exists():
            try:
                payload = interrupt_file.read_text()
                interrupt_file.unlink()
                return f"[QUEUED TASK]\n{payload}"
            except OSError:
                pass
        fresh = [
            m
            for m in _adapter.history(
                _state["channel"], _state["thread"], limit=50, after=_state["last_seen"]
            )
            if m.sender_id != _adapter.bot_user_id
        ]
        if fresh:
            _state["last_seen"] = fresh[-1].id
            return f"[NEW MESSAGES]\n{format_messages(fresh)}"
        time.sleep(2.0)
    return "No new messages before timeout."


@mcp.tool()
def resolve_name(query: str) -> str:
    """Resolve a name or email fragment to matching users for @-mentioning."""
    q = query.lower()
    matches = [u for u in _adapter.users() if q in u.name.lower() or q in u.email.lower()]
    if not matches:
        return f"No users matching '{query}'."
    return "\n".join(f"{u.name} <{u.email}>" for u in matches)


@mcp.tool()
def get_user_info(email: str) -> str:
    """Look up a user by email."""
    for u in _adapter.users():
        if u.email == email:
            return f"{u.name} <{u.email}> (id={u.id}, role={u.role})"
    return f"No user with email {email}."


@mcp.tool()
def list_channels() -> str:
    """List available channels."""
    return "\n".join(c.name for c in _adapter.channels()) or "No channels."


@mcp.tool()
def get_channel_threads(channel: str) -> str:
    """List recent threads in a channel."""
    cid = _channel_id_for(channel)
    if cid is None:
        return f"No channel named {channel}."
    return "\n".join(_adapter.threads(cid)) or "No threads."


@mcp.tool()
def end_session(message: str = "") -> str:
    """Close the session cleanly, writing the markers the daemon watches for."""
    if message and _state["channel"]:
        _record_sent(_adapter.post(_state["channel"], _state["thread"], _with_prefix(message)))
    try:
        (_workspace / ".clean_exit").write_text(str(int(time.time())))
    except OSError:
        pass
    return "Session closed."


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
