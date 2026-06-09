"""Chat helper functions extracted from listener.py.

Stateless (or cache-passing) utilities for interacting with the chat API.
Higher-level functions that need spawn dispatch take the full listener object.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console

if TYPE_CHECKING:
    from lib.chat.types import ChatEvent
    from lib.listener import ChatListener

console = Console()

# Threads or messages matching these prefixes are invisible to the bot.
# Stricter than the chat MCP server's filter_for_bot() which uses substring
# matching — we require the keyword at the start of the thread to avoid false
# positives (e.g. "/nb" inside "Q3/November").
_OPTOUT_KEYWORDS = ("/nobots", "/nb")


def _is_optout_topic(topic: str, content: str = "") -> bool:
    """Return True if a thread or message should be hidden from the bot."""
    topic_lower = topic.lower()
    if any(topic_lower.startswith(kw) for kw in _OPTOUT_KEYWORDS):
        return True
    if content:
        content_stripped = content.strip().lower()
        if any(content_stripped.startswith(kw) for kw in _OPTOUT_KEYWORDS):
            return True
    return False


# ── Low-level helpers (take client directly) ────────────────────────


def send_admin_message(
    client, admin_email: str, content: str, logger: logging.Logger | None = None
) -> None:
    """Send a direct message to the admin."""
    try:
        client.dm([admin_email], content)
    except Exception as exc:
        # Log failures so broken creds are visible
        try:
            if logger:
                logger.debug("Admin DM failed: %s", exc)
        except AttributeError:
            pass  # logger not yet initialized


def react_to_message(
    client, message_id: int, emoji_name: str, logger: logging.Logger | None = None
) -> None:
    """Best-effort emoji reaction on a chat message."""
    try:
        client.react(message_id, emoji_name)
    except Exception:
        if logger:
            logger.debug("React :%s: on %s exception", emoji_name, message_id, exc_info=True)


def remove_reaction(
    client, message_id: int, emoji_name: str, logger: logging.Logger | None = None
) -> None:
    """Best-effort remove emoji reaction from a chat message."""
    try:
        client.unreact(message_id, emoji_name)
    except Exception:
        if logger:
            logger.debug("Remove :%s: on %s exception", emoji_name, message_id, exc_info=True)


def resolve_user_name(
    client, email: str, cache: dict, logger: logging.Logger | None = None
) -> str:
    """Resolve an email to a chat full name for @-mentions.

    Returns the full name if found, otherwise returns the email as-is.
    Results are cached in the provided dict for the lifetime of the caller.
    """
    if not email or "@" not in email:
        return email
    if email in cache:
        return cache[email]
    try:
        for user in client.users():
            cache[user.email] = user.name
    except Exception:
        if logger:
            logger.debug("Failed to fetch users for name resolution", exc_info=True)
    # Cache negative lookups to avoid re-fetching for typo'd emails
    cache.setdefault(email, email)
    return cache[email]


def is_channel_private(
    client, stream_id: int, cache: dict, logger: logging.Logger | None = None
) -> bool:
    """Check if a channel is private via single-channel lookup.
    Results are cached by stream_id in the provided dict."""
    if stream_id in cache:
        return cache[stream_id]

    try:
        channel = client.channel(stream_id)
        if channel is not None:
            private = channel.private
            cache[stream_id] = private
            return private
    except Exception as exc:
        if logger:
            logger.warning("Failed to check stream %s privacy: %s", stream_id, exc)
        return True  # fail-closed but don't cache -- retry on next @mention

    # Fail-closed: if we can't determine, assume private
    cache[stream_id] = True
    return True


_ROLE_GUEST = 600
_AUTO_ALLOW_DOMAINS = ("example.com", "chat.example.com")


def is_guest_blocked(
    client,
    sender_id: int,
    sender_email: str,
    cache: dict[int, int],
    whitelist: frozenset[str],
    logger: logging.Logger | None = None,
) -> bool:
    """Return True if sender is a guest user and not whitelisted.

    Auto-allows @example.com and @chat.example.com
    without an API call. For other domains, fetches and caches the
    sender's role via the adapter. Fail-open on API errors.
    """
    domain = sender_email.rsplit("@", 1)[-1] if "@" in sender_email else ""
    if domain in _AUTO_ALLOW_DOMAINS:
        return False

    if sender_email in whitelist:
        return False

    if sender_id in cache:
        return cache[sender_id] == _ROLE_GUEST

    try:
        user = client.user(sender_id)
        if user is not None:
            role = user.role
            cache[sender_id] = role
            return role == _ROLE_GUEST
        if logger:
            logger.warning("No user found for %s", sender_id)
        return True  # fail-closed when the user can't be resolved
    except Exception as exc:
        if logger:
            logger.warning("Failed to fetch role for user %s: %s", sender_id, exc)
        return False  # fail-open on network errors — don't block on transient failures


# ── Chat background poller ──────────────────────────────────────────


def poll_chat_messages(
    client,
    bot_user_id: int,
    workspace: Path,
    stream: str,
    topic: str,
    trigger_message_id: int | None,
    stop_event: threading.Event,
    logger: logging.Logger,
) -> None:
    """Background thread: poll chat for new messages, write to file for hook.

    Runs every 15s per session. Writes pre-formatted additionalContext JSON
    to ``<workspace>/.pending_messages_hook``. The bash hook atomically
    consumes this file on each tool call.

    Backpressure: if the file still exists (hook hasn't consumed it yet),
    the poller skips that cycle to avoid overwriting unread messages.
    ``last_message_id`` only advances after a successful write.
    """
    from lib.security import wrap_external_content

    pending_path = workspace / ".pending_messages_hook"
    tmp_path = workspace / ".pending_messages_hook.tmp"
    last_message_id = trigger_message_id or 0

    # If no trigger_message_id (e.g. scheduled / channel tasks), seed
    # from the newest message so we only watch for NEW messages, not
    # dump ancient history into the session.
    if not trigger_message_id:
        try:
            seed = client.history(stream, topic, limit=1)
            if seed:
                last_message_id = seed[-1].id
        except Exception:
            pass  # best-effort -- will start from 0 and filter naturally

    while not stop_event.is_set():
        stop_event.wait(timeout=15)
        if stop_event.is_set():
            break

        # Skip if hook hasn't consumed the previous file (backpressure)
        if pending_path.exists():
            continue

        try:
            messages = client.history(stream, topic, limit=50, after=last_message_id)

            # Filter: only messages after anchor, exclude bot's own and /nobots
            messages = [
                m for m in messages
                if m.id > last_message_id
                and m.sender_id != bot_user_id
                and not _is_optout_topic(m.thread, m.text)
            ]

            if not messages:
                continue

            # Format messages inline (avoid importing the chat MCP server in listener)
            lines = []
            for m in messages:
                sender = (m.sender_name or "Unknown").replace('"', '&quot;')
                lines.append(f'<msg user="{sender}" id="{m.id}">{m.text}</msg>')
            formatted = "\n".join(lines)

            context = (
                f"[NEW MESSAGES in #{stream} > {topic}]\n"
                f"{wrap_external_content(formatted, 'chat_new_messages')}\n"
                f"[END NEW MESSAGES — address these before continuing]"
            )

            hook_json = json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": context,
                }
            })

            # Atomic write: tmp + os.replace()
            tmp_path.write_text(hook_json)
            os.replace(tmp_path, pending_path)

            # Advance anchor only after successful write
            last_message_id = messages[-1].id

        except Exception:
            logger.debug(
                "Chat poller error for #%s > %s", stream, topic,
                exc_info=True,
            )


# ── Event handling ──────────────────────────────────────────────────


def _send_block_notice(listener: ChatListener, stream: str, topic: str) -> None:
    """Post a polite refusal when an @mention is blocked."""
    try:
        listener.client.post(stream, topic, ":no_entry: Not available in this channel.")
    except Exception:
        listener.logger.debug(
            "Failed to send block notice to #%s > %s", stream, topic,
            exc_info=True,
        )


def handle_event(listener: ChatListener, event: ChatEvent) -> None:
    """Process a single chat event.

    Wrapped in try/except so a malformed event doesn't crash
    the entire listener daemon.
    """
    try:
        _handle_event_inner(listener, event)
    except Exception as exc:
        listener.logger.exception("Error handling chat event: %s", exc)


def _handle_event_inner(listener: ChatListener, event: ChatEvent) -> None:
    """Inner event handler -- may raise on malformed events."""
    if listener.shutting_down.is_set():
        return

    if not event.is_mention:
        return

    msg = event.message
    if not msg:
        return

    # Ignore our own messages
    if msg.sender_id == listener.bot_user_id:
        return

    stream = msg.channel
    topic = msg.thread
    if not stream or not topic:
        listener.logger.warning("Malformed event — missing stream or topic: %s", event)
        return

    # Respect /nobots and /nb (prefix match; see _OPTOUT_KEYWORDS comment)
    if _is_optout_topic(topic, msg.text):
        listener.logger.info(
            "Ignoring @mention in nobots context: #%s > %s", stream, topic
        )
        console.print(f"[yellow]Blocked:[/yellow] #{stream} > {topic} — /nobots")
        return

    user_email = msg.sender_email or "unknown"
    sender_id = msg.sender_id
    message_id = msg.id
    stream_id = msg.channel_id

    console.print(f"[cyan]@mention:[/cyan] #{stream} > {topic} (from {user_email})")
    listener.logger.info(
        "@mention: #%s > %s from %s", stream, topic, user_email
    )

    # Dispatch everything (privacy check, spawn) to a background thread so
    # the chat event loop isn't blocked.  spawn_session's sentinel pattern
    # (sessions_lock + unique session_id) handles all concurrency races.
    def _dispatch():
        try:
            # Block private channels -- model can't read messages so session is useless
            if stream_id is None:
                listener.logger.warning("Stream message missing stream_id, dropping: %s", message_id)
                return
            if is_channel_private(listener.client, stream_id, listener._stream_private, listener.logger):
                listener.logger.warning(
                    "Ignoring @mention in private stream #%s > %s (from %s)",
                    stream, topic, user_email,
                )
                console.print(
                    f"[yellow]Blocked:[/yellow] #{stream} > {topic} — private stream"
                )
                if stream_id in listener._stream_private:
                    _send_block_notice(listener, stream, topic)
                return

            # Block guest users unless whitelisted
            if listener.config.access_control.block_guests and sender_id is not None:
                if is_guest_blocked(
                    listener.client,
                    sender_id,
                    user_email,
                    listener._user_role_cache,
                    listener._guest_whitelist,
                    listener.logger,
                ):
                    listener.logger.warning(
                        "Ignoring @mention from guest %s in #%s > %s",
                        user_email, stream, topic,
                    )
                    console.print(
                        f"[yellow]Blocked:[/yellow] #{stream} > {topic} — guest user {user_email}"
                    )
                    _send_block_notice(listener, stream, topic)
                    return

            from lib.session_spawn import spawn_session
            spawn_session(listener, stream, topic, user_email, trigger_message_id=message_id)
        except Exception:
            listener.logger.exception("Spawn dispatch failed: #%s > %s", stream, topic)

    threading.Thread(target=_dispatch, daemon=True, name=f"spawn-{stream}-{topic}").start()
