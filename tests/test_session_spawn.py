"""Tests for lib.session_spawn — _pre_inject_context helper."""

from __future__ import annotations

import logging
import threading
from collections import deque
from pathlib import Path
from unittest.mock import MagicMock, patch

from lib.chat.types import Message
from lib.config import AgentConfig, ClaudeConfig, Config
from lib.models import QueuedRequest
from lib.session_spawn import (
    _pre_inject_context,
    _strip_flag_with_value,
    spawn_session,
)

# ── _strip_flag_with_value (A/B --max-thinking-tokens stripping) ──────


def test_strip_flag_removes_flag_and_value() -> None:
    """Strips the flag and its following value token (two-token form)."""
    parts = ["claude", "--model", "opus[1m]", "--max-thinking-tokens", "16000", "-p"]
    assert _strip_flag_with_value(parts, "--max-thinking-tokens") == [
        "claude", "--model", "opus[1m]", "-p",
    ]


def test_strip_flag_handles_shlex_quoted_tokens() -> None:
    """Matches on the unquoted form when shlex.quote wrapped the token."""
    parts = ["claude", "'--max-thinking-tokens'", "'16000'", "--verbose"]
    assert _strip_flag_with_value(parts, "--max-thinking-tokens") == ["claude", "--verbose"]


def test_strip_flag_absent_is_noop() -> None:
    """Leaves the list unchanged when the flag isn't present (4.6 config without it)."""
    parts = ["claude", "--model", "opus[1m]", "--verbose"]
    assert _strip_flag_with_value(parts, "--max-thinking-tokens") == parts


def test_select_model_then_strip_for_non_46() -> None:
    """End-to-end: a non-4.6 arm keeps everything except the thinking flag+value."""
    cc = ClaudeConfig(model_weights={"claude-opus-4-8[1m]": 100})
    selected = cc.select_model()
    assert selected == "claude-opus-4-8[1m]"
    flags = ["claude", "--max-thinking-tokens", "16000", "--verbose"]
    if "opus-4-6" not in selected:
        flags = _strip_flag_with_value(flags, "--max-thinking-tokens")
    assert flags == ["claude", "--verbose"]


def test_select_model_all_zero_weights_disabled() -> None:
    """All-zero weights are treated as disabled, not a crash."""
    assert ClaudeConfig(model_weights={"a": 0, "b": 0}).select_model() is None


# ── _pre_inject_context ──────────────────────────────────────────────


def test_pre_inject_success() -> None:
    """Returns startup prompt with conversation history on success."""
    client = MagicMock()
    client.history.return_value = [
        Message(
            id=100,
            channel="engineering",
            thread="test-topic",
            sender_id=7,
            sender_name="Alice",
            text="Hey @bot can you help?",
            ts=1700000000,
            sender_email="alice@example.com",
        ),
    ]

    result = _pre_inject_context(
        client, "engineering", "test-topic", 100,
        "TestBot", "[time] ", logging.getLogger("test"),
    )

    assert result is not None
    assert "Your session is already active" in result
    assert "CONVERSATION HISTORY" in result
    assert result.startswith("[time] ")
    # Should NOT contain set_context instruction
    assert "set_context" not in result


def test_pre_inject_api_failure() -> None:
    """Returns None when chat API yields no messages."""
    client = MagicMock()
    client.history.return_value = []

    result = _pre_inject_context(
        client, "engineering", "test-topic", 100,
        "TestBot", "", logging.getLogger("test"),
    )

    assert result is None


def test_pre_inject_empty_messages() -> None:
    """Returns None when the history is empty."""
    client = MagicMock()
    client.history.return_value = []

    result = _pre_inject_context(
        client, "engineering", "test-topic", 100,
        "TestBot", "", logging.getLogger("test"),
    )

    assert result is None


def test_pre_inject_exception() -> None:
    """Returns None when history raises an exception."""
    client = MagicMock()
    client.history.side_effect = ConnectionError("network down")

    result = _pre_inject_context(
        client, "engineering", "test-topic", 100,
        "TestBot", "", logging.getLogger("test"),
    )

    assert result is None


def test_pre_inject_api_params() -> None:
    """Verifies correct chat API parameters are passed."""
    client = MagicMock()
    client.history.return_value = []

    _pre_inject_context(
        client, "my-stream", "my-topic", 42,
        "Bot", "", logging.getLogger("test"),
    )

    client.history.assert_called_once_with("my-stream", "my-topic", limit=20)


# ── spawn_session timeout handling ──────────────────────────────────────


class _TimeoutSemaphore:
    def __init__(self) -> None:
        self.timeout: int | None = None

    def acquire(self, timeout: int | None = None) -> bool:
        self.timeout = timeout
        return False


class _FakeListener:
    def __init__(self) -> None:
        self.config = Config(
            agent=AgentConfig(
                max_concurrent_sessions=10,
                session_init_timeout=7,
            )
        )
        self.active_sessions = {}
        self.sessions_lock = threading.Lock()
        self.queue = deque()
        self.init_semaphore = _TimeoutSemaphore()
        self.logger = MagicMock()
        self.shutting_down = threading.Event()
        self.client = MagicMock()
        self.bot_user_id = 1
        self.bot_name = "TestBot"
        self.log_dir = Path("/tmp")
        self._system_prompt = None
        self.admin_dms: list[str] = []
        self.admin_dm_active_session_counts: list[int] = []
        self.reactions: list[tuple[int, str]] = []

    @staticmethod
    def _session_key(stream: str, topic: str) -> tuple[str, str]:
        return (stream.lower(), topic.lower())

    def _active_count_locked(self) -> int:
        return sum(
            1
            for session in self.active_sessions.values()
            if session.process is None or session.process.poll() is None
        )

    def _react_to_message(self, message_id: int, emoji_name: str) -> None:
        self.reactions.append((message_id, emoji_name))

    def _send_admin_dm(self, content: str) -> None:
        self.admin_dm_active_session_counts.append(len(self.active_sessions))
        self.admin_dms.append(content)


def test_spawn_timeout_uses_configured_seconds_and_notifies_admin() -> None:
    """A new-session init timeout removes the sentinel and sends an admin DM."""
    listener = _FakeListener()

    with patch(
        "lib.session_spawn.load_auth_with_email",
        return_value=("oauth@example.com", "token"),
    ):
        spawn_session(
            listener,
            "engineering",
            "ops",
            "requester@example.com",
            trigger_message_id=123,
            trigger_type="transcript",
            trigger_ref="doc-abc",
        )

    assert listener.init_semaphore.timeout == 7
    assert listener.active_sessions == {}
    assert listener.admin_dm_active_session_counts == [0]
    assert len(listener.admin_dms) == 1
    admin_dm = listener.admin_dms[0]
    assert "Timeout: 7s" in admin_dm
    assert "Stream/topic: #engineering > ops" in admin_dm
    assert "Trigger type: transcript" in admin_dm
    assert "Trigger ref: doc-abc" in admin_dm
    # Stream notice posted with topic as label (no display_name passed)
    listener.client.post.assert_called_once()
    channel, thread, content = listener.client.post.call_args[0]
    assert channel == "engineering"
    assert thread == "ops"
    assert "ops" in content
    assert "timed out before starting" in content
    assert ":hourglass:" in content


def test_spawn_timeout_stream_notice_uses_display_name() -> None:
    """Stream notice uses display_name when provided instead of topic."""
    listener = _FakeListener()

    with patch(
        "lib.session_spawn.load_auth_with_email",
        return_value=("oauth@example.com", "token"),
    ):
        spawn_session(
            listener,
            "eng-general",
            "sensor stats",
            "requester@example.com",
            trigger_message_id=123,
            display_name="sensor-stats weekly",
        )

    content = listener.client.post.call_args[0][2]
    assert "`sensor-stats weekly`" in content
    assert "timed out before starting" in content


def test_spawn_timeout_notice_precedes_queued_timeout_notice() -> None:
    """The dropped session is announced before synchronously draining queued work."""
    listener = _FakeListener()
    listener.queue.append(
        QueuedRequest(
            stream="engineering",
            topic="queued stats",
            user_email="requester@example.com",
            queued_at=0,
            display_name="queued-stats weekly",
        )
    )

    with patch(
        "lib.session_spawn.load_auth_with_email",
        return_value=("oauth@example.com", "token"),
    ):
        spawn_session(
            listener,
            "engineering",
            "sensor stats",
            "requester@example.com",
            trigger_message_id=123,
            display_name="sensor-stats weekly",
        )

    messages = [call.args[2] for call in listener.client.post.call_args_list]
    assert len(messages) == 2
    assert "`sensor-stats weekly`" in messages[0]
    assert "`queued-stats weekly`" in messages[1]


def test_spawn_timeout_no_stream_notice_for_scheduled_dm() -> None:
    """No stream notice posted for __scheduled__ DM tasks."""
    listener = _FakeListener()

    with patch(
        "lib.session_spawn.load_auth_with_email",
        return_value=("oauth@example.com", "token"),
    ):
        spawn_session(
            listener,
            "__scheduled__",
            "task-abc",
            "requester@example.com",
            display_name="daily digest",
        )

    listener.client.post.assert_not_called()
    assert len(listener.admin_dms) == 1


def test_spawn_timeout_reports_default_mention_trigger_metadata() -> None:
    """Timeout DM uses the message ID when trigger metadata was not pre-filled."""
    listener = _FakeListener()

    with patch(
        "lib.session_spawn.load_auth_with_email",
        return_value=("oauth@example.com", "token"),
    ):
        spawn_session(
            listener,
            "engineering",
            "ops",
            "requester@example.com",
            trigger_message_id=456,
        )

    assert len(listener.admin_dms) == 1
    admin_dm = listener.admin_dms[0]
    assert "Trigger type: mention" in admin_dm
    assert "Trigger ref: 456" in admin_dm


def test_spawn_timeout_admin_dm_failure_still_cleans_up() -> None:
    """Admin DM failures must not leave the timeout sentinel active."""
    listener = _FakeListener()
    listener._send_admin_dm = MagicMock(side_effect=RuntimeError("chat down"))

    with patch(
        "lib.session_spawn.load_auth_with_email",
        return_value=("oauth@example.com", "token"),
    ):
        spawn_session(
            listener,
            "engineering",
            "ops",
            "requester@example.com",
            trigger_message_id=789,
        )

    assert listener.active_sessions == {}
    listener._send_admin_dm.assert_called_once()
