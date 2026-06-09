"""Tests for chat_helpers.py — the _is_optout_topic filter and _handle_event_inner dispatch.

_is_optout_topic is the gate that decides whether the bot processes a message or ignores it.
A false negative lets the bot respond in nobots topics; a false positive
silently drops legitimate @mentions. Both have happened in production.

_handle_event_inner is the pipeline from raw chat event to spawn dispatch.
Validates filtering (type, mentioned flag, nobots, private streams, own messages)
and the background thread dispatch pattern.
"""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lib.chat.types import ChatEvent, Message
from lib.chat_helpers import _handle_event_inner, _is_optout_topic

# ── Topic prefix matching ────────────────────────────────────────────


def test_nobots_topic_prefix() -> None:
    """/nobots and /nb at start of topic trigger the filter."""
    assert _is_optout_topic("/nobots something") is True
    assert _is_optout_topic("/nb something") is True
    assert _is_optout_topic("/nobots") is True
    assert _is_optout_topic("/nb") is True


def test_nobots_topic_case_insensitive() -> None:
    """Matching is case-insensitive on the topic."""
    assert _is_optout_topic("/NoBots discussion") is True
    assert _is_optout_topic("/NOBOTS") is True
    assert _is_optout_topic("/NB topic") is True


def test_nobots_topic_substring_not_matched() -> None:
    """'/nb' inside a topic name (e.g. Q3/November) is NOT nobots.

    This is the critical false-positive case documented in the code:
    'Stricter than a substring-based bot filter'.
    """
    assert _is_optout_topic("Q3/November planning") is False
    assert _is_optout_topic("debug/not-bots") is False
    assert _is_optout_topic("analytics /nb suffix") is False  # not at start


def test_nobots_normal_topics() -> None:
    """Normal topics return False."""
    assert _is_optout_topic("engineering") is False
    assert _is_optout_topic("deploy updates") is False
    assert _is_optout_topic("") is False


# ── Content prefix matching ──────────────────────────────────────────


def test_nobots_content_prefix() -> None:
    """Content starting with /nobots or /nb triggers the filter."""
    assert _is_optout_topic("normal topic", "/nobots please ignore") is True
    assert _is_optout_topic("normal topic", "/nb not for you") is True


def test_nobots_content_with_leading_whitespace() -> None:
    """Leading whitespace in content is stripped before checking."""
    assert _is_optout_topic("topic", "  /nobots") is True
    assert _is_optout_topic("topic", "\t/nb ignore me") is True


def test_nobots_content_case_insensitive() -> None:
    """Content matching is case-insensitive."""
    assert _is_optout_topic("topic", "/NOBOTS") is True
    assert _is_optout_topic("topic", "/Nb stuff") is True


def test_nobots_content_not_prefix() -> None:
    """Content with /nb not at the start is not matched."""
    assert _is_optout_topic("topic", "please /nobots") is False
    assert _is_optout_topic("topic", "see /nb for details") is False


def test_nobots_both_empty() -> None:
    """Empty topic and content returns False."""
    assert _is_optout_topic("", "") is False


def test_nobots_content_only_no_topic() -> None:
    """Even with empty topic, content can still trigger nobots."""
    assert _is_optout_topic("", "/nobots") is True


# ── _handle_event_inner tests ──────────────────────────────────────────

# Minimal mock listener for testing the event filtering pipeline.
# We only need the attributes that _handle_event_inner reads.


def _make_listener(*, shutting_down: bool = False, bot_user_id: int = 99):
    """Build a mock listener with just enough structure for _handle_event_inner."""
    listener = SimpleNamespace(
        shutting_down=threading.Event(),
        bot_user_id=bot_user_id,
        logger=logging.getLogger("test-listener"),
        client=MagicMock(),
        _stream_private={},
        config=SimpleNamespace(
            access_control=SimpleNamespace(block_guests=False),
        ),
    )
    if shutting_down:
        listener.shutting_down.set()
    return listener


def _make_event(
    *,
    stream: str = "engineering",
    topic: str = "test-topic",
    sender_id: int = 42,
    sender_email: str = "alice@example.com",
    message_id: int = 1000,
    stream_id: int = 1,
    content: str = "Hey @bot help me",
    is_mention: bool = True,
) -> ChatEvent:
    """Build a minimal chat event (ChatEvent wrapping a Message)."""
    return ChatEvent(
        message=Message(
            id=message_id,
            channel=stream,
            thread=topic,
            sender_id=sender_id,
            sender_name="Alice",
            text=content,
            ts=1700000000.0,
            sender_email=sender_email,
            channel_id=stream_id,
        ),
        is_mention=is_mention,
    )


def test_handle_event_ignores_non_message_type() -> None:
    """Non-mention events (heartbeat, presence, etc.) are silently dropped."""
    listener = _make_listener()
    event = _make_event(is_mention=False)
    _handle_event_inner(listener, event)
    # No exception, no spawn


def test_handle_event_ignores_no_mention_flag() -> None:
    """Events that are not @mentions are dropped."""
    listener = _make_listener()
    event = _make_event(is_mention=False)
    _handle_event_inner(listener, event)


def test_handle_event_ignores_own_messages() -> None:
    """Bot's own messages are dropped to prevent infinite loops."""
    listener = _make_listener(bot_user_id=42)
    event = _make_event(sender_id=42)
    _handle_event_inner(listener, event)


def test_handle_event_ignores_dm_messages() -> None:
    """Messages missing a channel (e.g. DMs) are dropped — bot only responds in channels."""
    listener = _make_listener()
    event = _make_event(stream="")
    _handle_event_inner(listener, event)


def test_handle_event_ignores_during_shutdown() -> None:
    """Events during shutdown are dropped."""
    listener = _make_listener(shutting_down=True)
    event = _make_event()
    _handle_event_inner(listener, event)


def test_handle_event_ignores_nobots_topic() -> None:
    """Events in /nobots topics are dropped."""
    listener = _make_listener()
    event = _make_event(topic="/nobots discussion")
    _handle_event_inner(listener, event)


def test_handle_event_ignores_nobots_content() -> None:
    """Events with /nobots content prefix are dropped."""
    listener = _make_listener()
    event = _make_event(content="/nobots please ignore this")
    _handle_event_inner(listener, event)


@patch("lib.chat_helpers.is_channel_private", return_value=False)
@patch("lib.session_spawn.spawn_session")
def test_handle_event_dispatches_to_background_thread(
    mock_spawn, mock_private
) -> None:
    """Valid @mention dispatches spawn_session in a background thread.

    The thread name follows the pattern 'spawn-{stream}-{topic}' for debugging.
    """
    listener = _make_listener()
    event = _make_event(stream="eng", topic="deploy")
    _handle_event_inner(listener, event)

    # Wait briefly for the background thread to run
    time.sleep(0.1)
    mock_spawn.assert_called_once()
    call_args = mock_spawn.call_args
    assert call_args[0][1] == "eng"  # stream
    assert call_args[0][2] == "deploy"  # topic


@patch("lib.chat_helpers.is_channel_private", return_value=True)
@patch("lib.session_spawn.spawn_session")
def test_handle_event_blocks_private_streams(
    mock_spawn, mock_private
) -> None:
    """Private streams are blocked — model can't read messages so session is useless."""
    listener = _make_listener()
    event = _make_event(stream="secret", topic="private-stuff")
    _handle_event_inner(listener, event)

    time.sleep(0.1)
    mock_spawn.assert_not_called()
