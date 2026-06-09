"""Tests for lib.listener — pure-function unit tests.

Tests the static/pure methods on ChatListener that don't require
a chat connection: SessionExitReason classification, duration
formatting, session key normalization, and JSONFormatter output.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from lib.chat.types import Identity
from lib.config import (
    AgentConfig,
    ChatConfig,
    Config,
    MemoryConfig,
    SandboxConfig,
    SchedulerConfig,
    WorkspacesConfig,
)
from lib.listener import ChatListener, JSONFormatter
from lib.log_parser import extract_claude_session_id
from lib.session_monitor import (
    RateLimitInfo,
    SessionExitReason,
    classify_exit,
    detect_rate_limit,
    format_duration,
)

# ── SessionExitReason + _classify_exit ──────────────────────────────────


def test_classify_clean_exit() -> None:
    """Clean exit marker present → CLEAN regardless of exit code."""
    assert classify_exit(0, True) == SessionExitReason.CLEAN
    assert classify_exit(1, True) == SessionExitReason.CLEAN
    assert classify_exit(-9, True) == SessionExitReason.CLEAN


def test_classify_abandoned() -> None:
    """Exit code 0 without clean marker → ABANDONED."""
    assert classify_exit(0, False) == SessionExitReason.ABANDONED


def test_classify_crashed() -> None:
    """Positive non-zero exit code without clean marker → CRASHED."""
    assert classify_exit(1, False) == SessionExitReason.CRASHED
    assert classify_exit(2, False) == SessionExitReason.CRASHED
    assert classify_exit(127, False) == SessionExitReason.CRASHED
    assert classify_exit(128, False) == SessionExitReason.CRASHED  # boundary: not a signal


def test_classify_terminated() -> None:
    """Negative exit code (signal) without clean marker → TERMINATED."""
    assert classify_exit(-9, False) == SessionExitReason.TERMINATED
    assert classify_exit(-15, False) == SessionExitReason.TERMINATED
    assert classify_exit(-1, False) == SessionExitReason.TERMINATED


def test_classify_terminated_systemd() -> None:
    """Systemd-run --pipe exits with 128+signal → TERMINATED."""
    assert classify_exit(129, False) == SessionExitReason.TERMINATED  # 128+SIGHUP
    assert classify_exit(137, False) == SessionExitReason.TERMINATED  # 128+SIGKILL
    assert classify_exit(143, False) == SessionExitReason.TERMINATED  # 128+SIGTERM
    assert classify_exit(255, False) == SessionExitReason.TERMINATED  # edge


# ── SessionExitReason enum values ───────────────────────────────────────


def test_exit_reason_values() -> None:
    """All enum members have their expected string values."""
    assert SessionExitReason.CLEAN.value == "clean"
    assert SessionExitReason.TIMEOUT.value == "timeout"
    assert SessionExitReason.CRASHED.value == "crashed"
    assert SessionExitReason.TERMINATED.value == "terminated"
    assert SessionExitReason.RATE_LIMITED.value == "rate_limited"


# ── detect_rate_limit ──────────────────────────────────────────────────


def test_detect_rate_limit_found(tmp_path: Path) -> None:
    """Detects rate_limit_event and extracts reset info."""
    log = tmp_path / "test.log"
    log.write_text(
        '{"type":"system","subtype":"init","model":"claude-opus-4-6"}\n'
        '{"type":"rate_limit_event","rate_limit_info":{"status":"rejected",'
        '"rateLimitType":"seven_day","resetsAt":1775584800}}\n'
        '{"type":"result","subtype":"success","is_error":true}\n'
    )
    result = detect_rate_limit(log)
    assert result is not None
    assert isinstance(result, RateLimitInfo)
    assert "seven_day" in result.detail
    assert "resets" in result.detail
    assert result.resets_at == 1775584800.0


def test_detect_rate_limit_none(tmp_path: Path) -> None:
    """Returns None when no rate limit event in log."""
    log = tmp_path / "test.log"
    log.write_text(
        '{"type":"system","subtype":"init","model":"claude-opus-4-6"}\n'
        '{"type":"result","subtype":"success","is_error":true}\n'
    )
    assert detect_rate_limit(log) is None


def test_detect_rate_limit_no_resets_at(tmp_path: Path) -> None:
    """Returns RateLimitInfo with resets_at=None when resetsAt is missing."""
    log = tmp_path / "test.log"
    log.write_text(
        '{"type":"rate_limit_event","rate_limit_info":{"rateLimitType":"five_hour"}}\n'
    )
    result = detect_rate_limit(log)
    assert result is not None
    assert result.detail == "five_hour"
    assert result.resets_at is None


def test_detect_rate_limit_missing_file() -> None:
    """Returns None for missing/nonexistent log file."""
    assert detect_rate_limit(Path("/nonexistent/file.log")) is None
    assert detect_rate_limit(None) is None


# ── mark_rate_limited + load_auth_with_email ──────────────────────────


def test_mark_rate_limited_skips_token(monkeypatch) -> None:
    """load_auth_with_email skips a rate-limited token."""
    import time

    from lib import config

    monkeypatch.setattr(config, "_rate_limited", {})
    monkeypatch.setattr(
        config, "_load_tokens",
        lambda: {"a@test.com": "tok_a", "b@test.com": "tok_b"},
    )
    # Mark a@test.com limited until far future
    config.mark_rate_limited("a@test.com", time.time() + 99999)

    # Multiple draws should all pick b@test.com
    for _ in range(20):
        email, loaded_value = config.load_auth_with_email()
        assert email == "b@test.com"
        assert loaded_value == "tok_b"

    # Cleanup
    monkeypatch.setattr(config, "_rate_limited", {})


def test_all_tokens_limited_returns_none(monkeypatch) -> None:
    """When all tokens are limited, returns ("", None)."""
    import time

    from lib import config

    now = time.time()
    monkeypatch.setattr(config, "_rate_limited", {})
    monkeypatch.setattr(
        config, "_load_tokens",
        lambda: {"a@test.com": "tok_a", "b@test.com": "tok_b"},
    )
    config.mark_rate_limited("a@test.com", now + 100)
    config.mark_rate_limited("b@test.com", now + 99999)

    email, token = config.load_auth_with_email()
    assert email == ""
    assert token is None

    # Cleanup
    monkeypatch.setattr(config, "_rate_limited", {})


def test_expired_rate_limits_cleaned(monkeypatch) -> None:
    """Expired rate limits are cleaned up and token becomes available."""
    import time

    from lib import config

    monkeypatch.setattr(config, "_rate_limited", {})
    monkeypatch.setattr(
        config, "_load_tokens",
        lambda: {"a@test.com": "tok_a"},
    )
    # Mark as limited in the past (already expired)
    config.mark_rate_limited("a@test.com", time.time() - 1)

    email, loaded_value = config.load_auth_with_email()
    assert email == "a@test.com"
    assert loaded_value == "tok_a"
    # Should have cleaned the expired entry
    assert "a@test.com" not in config._rate_limited


# ── _format_duration ────────────────────────────────────────────────────


def test_format_seconds_only() -> None:
    """Durations under 60s show seconds."""
    assert format_duration(0) == "0s"
    assert format_duration(30) == "30s"
    assert format_duration(59) == "59s"


def test_format_minutes_and_seconds() -> None:
    """Durations 1-59 minutes show minutes and seconds."""
    assert format_duration(60) == "1m 0s"
    assert format_duration(90) == "1m 30s"
    assert format_duration(3599) == "59m 59s"


def test_format_hours_and_minutes() -> None:
    """Durations >= 1 hour show hours and minutes."""
    assert format_duration(3600) == "1h 0m"
    assert format_duration(3660) == "1h 1m"
    assert format_duration(7200) == "2h 0m"
    assert format_duration(7290) == "2h 1m"


def test_format_fractional_seconds() -> None:
    """Fractional seconds are truncated (int conversion)."""
    assert format_duration(0.9) == "0s"
    assert format_duration(61.7) == "1m 1s"


# ── _session_key ────────────────────────────────────────────────────────


def test_session_key_lowercase() -> None:
    """Session keys are case-insensitive via lowercasing."""
    assert ChatListener._session_key("Engineering", "Deploy") == ("engineering", "deploy")


def test_session_key_already_lower() -> None:
    """Already-lowercase inputs produce the expected key."""
    assert ChatListener._session_key("eng", "topic") == ("eng", "topic")


def test_session_key_mixed_case() -> None:
    """Mixed case produces same key as lowercase."""
    key1 = ChatListener._session_key("ENG-LLM", "Test Topic")
    key2 = ChatListener._session_key("eng-llm", "test topic")
    assert key1 == key2


# ── run startup order ─────────────────────────────────────────────────


class _FakeStartupChatClient:
    def __init__(self, config=None) -> None:
        self.config = config

    def identity(self) -> Identity:
        return Identity(user_id=1, name="Test Bot", email="bot@example.com")

    def listen(self, on_event) -> None:
        pass


class _FakeStartupThread:
    def __init__(self, *args, **kwargs) -> None:
        self.name = kwargs.get("name", "thread")

    def start(self) -> None:
        pass


def _make_startup_listener(
    monkeypatch,
    tmp_path: Path,
    events: list[str],
    *,
    start_http_server=None,
    ensure_fresh=None,
    fake_threads: bool = False,
) -> ChatListener:
    import lib.listener as listener_module
    import lib.npm_cache as npm_cache
    import lib.session_resume as session_resume

    def setup_logging(self: ChatListener) -> None:
        events.append("setup_logging")
        self.logger = logging.getLogger("test-listener")

    def chown_dbs(self: ChatListener) -> None:
        events.append("chown_dbs")

    def kill_orphans(self: ChatListener) -> tuple[int, list[Path]]:
        events.append("kill_orphan_sessions")
        return 0, []

    def default_start_http_server(listener: ChatListener, port: int) -> None:
        events.append(f"start_http_server:{port}")

    def default_ensure_fresh(max_age_hours: int = 0) -> None:
        events.append("npm_ensure_fresh")

    monkeypatch.setattr(listener_module, "get_client", lambda config: _FakeStartupChatClient())
    monkeypatch.setattr(
        listener_module,
        "init_session_db",
        lambda path: events.append("init_session_db"),
    )
    monkeypatch.setattr(
        listener_module,
        "start_http_server",
        start_http_server or default_start_http_server,
    )
    monkeypatch.setattr(
        listener_module,
        "cleanup_stale_workspaces",
        lambda config, exclude: events.append("cleanup_stale_workspaces") or 0,
    )
    monkeypatch.setattr(
        listener_module,
        "start_orphan_cleanup_thread",
        lambda: events.append("start_orphan_cleanup_thread"),
    )
    if fake_threads:
        monkeypatch.setattr(listener_module.threading, "Thread", _FakeStartupThread)
    monkeypatch.setattr(ChatListener, "_setup_logging", setup_logging)
    monkeypatch.setattr(ChatListener, "_chown_dbs", chown_dbs)
    monkeypatch.setattr(ChatListener, "_kill_orphan_sessions", kill_orphans)
    monkeypatch.setattr(
        session_resume,
        "recover_from_restart",
        lambda listener: events.append("recover_from_restart") or 0,
    )
    monkeypatch.setattr(
        npm_cache,
        "set_home",
        lambda path: events.append("npm_set_home"),
    )
    monkeypatch.setattr(
        npm_cache,
        "ensure_fresh",
        ensure_fresh or default_ensure_fresh,
    )

    config = Config(
        agent=AgentConfig(http_port=9123, transcript_polling=False),
        chat=ChatConfig(store_path=str(tmp_path / "chat.db")),
        workspaces=WorkspacesConfig(base_path=str(tmp_path / "workspaces")),
        memory=MemoryConfig(base_path=str(tmp_path / "data")),
        scheduler=SchedulerConfig(enabled=False),
        sandbox=SandboxConfig(enabled=False),
    )
    return ChatListener(config)


def test_run_starts_http_before_slow_startup_work(monkeypatch, tmp_path: Path) -> None:
    """Dashboard HTTP binds before restart recovery and heavier startup work."""
    events: list[str] = []

    def stop_after_npm_sync(max_age_hours: int = 0) -> None:
        events.append("npm_ensure_fresh")
        raise RuntimeError("stop-listener")

    listener = _make_startup_listener(
        monkeypatch,
        tmp_path,
        events,
        ensure_fresh=stop_after_npm_sync,
    )

    with pytest.raises(RuntimeError, match="stop-listener"):
        listener.run()

    http_event = "start_http_server:9123"
    assert events.count(http_event) == 1
    assert (
        events.index("setup_logging")
        < events.index("init_session_db")
        < events.index("chown_dbs")
        < events.index(http_event)
    )
    for later_event in (
        "kill_orphan_sessions",
        "recover_from_restart",
        "cleanup_stale_workspaces",
        "npm_set_home",
        "npm_ensure_fresh",
    ):
        assert events.index(http_event) < events.index(later_event)


def test_run_defers_http_bind_failure_until_after_startup_cleanup(
    monkeypatch, tmp_path: Path
) -> None:
    """Port conflicts still allow startup cleanup/recovery before aborting."""
    events: list[str] = []

    def fail_http_server(listener: ChatListener, port: int) -> None:
        events.append(f"start_http_server:{port}")
        raise OSError("port busy")

    listener = _make_startup_listener(
        monkeypatch,
        tmp_path,
        events,
        start_http_server=fail_http_server,
        fake_threads=True,
    )

    with pytest.raises(OSError, match="port busy"):
        listener.run()

    http_event = "start_http_server:9123"
    assert events.count(http_event) == 1
    assert (
        events.index("setup_logging")
        < events.index("init_session_db")
        < events.index("chown_dbs")
        < events.index(http_event)
    )
    for later_event in (
        "kill_orphan_sessions",
        "recover_from_restart",
        "cleanup_stale_workspaces",
        "npm_set_home",
        "npm_ensure_fresh",
        "start_orphan_cleanup_thread",
    ):
        assert events.index(http_event) < events.index(later_event)


# ── JSONFormatter ───────────────────────────────────────────────────────


def test_json_formatter_produces_valid_json() -> None:
    """JSONFormatter output is parseable JSON."""
    formatter = JSONFormatter()
    record = logging.LogRecord(
        name="maestro",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="Test message",
        args=(),
        exc_info=None,
    )
    output = formatter.format(record)
    parsed = json.loads(output)
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "Test message"


def test_json_formatter_includes_all_fields() -> None:
    """JSONFormatter output has the expected keys."""
    formatter = JSONFormatter()
    record = logging.LogRecord(
        name="maestro",
        level=logging.WARNING,
        pathname="",
        lineno=0,
        msg="Warning msg",
        args=(),
        exc_info=None,
    )
    parsed = json.loads(formatter.format(record))
    expected_keys = {"timestamp", "level", "message", "session_id", "stream", "topic"}
    assert set(parsed.keys()) == expected_keys


def test_json_formatter_extra_fields() -> None:
    """Extra attributes on the record appear in the JSON output."""
    formatter = JSONFormatter()
    record = logging.LogRecord(
        name="maestro",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="Session event",
        args=(),
        exc_info=None,
    )
    record.session_id = "abc123"
    record.stream = "eng"
    record.topic = "deploy"

    parsed = json.loads(formatter.format(record))
    assert parsed["session_id"] == "abc123"
    assert parsed["stream"] == "eng"
    assert parsed["topic"] == "deploy"


def test_json_formatter_missing_extra_fields() -> None:
    """Missing extra attributes default to None."""
    formatter = JSONFormatter()
    record = logging.LogRecord(
        name="maestro",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="No extras",
        args=(),
        exc_info=None,
    )
    parsed = json.loads(formatter.format(record))
    assert parsed["session_id"] is None
    assert parsed["stream"] is None
    assert parsed["topic"] is None


# ── extract_claude_session_id ─────────────────────────────────────────


def test_extract_claude_session_id_happy_path(tmp_path: Path) -> None:
    """Extracts UUID from a valid init event on the first JSONL line."""
    log = tmp_path / "session.log"
    init_event = {
        "type": "system",
        "subtype": "init",
        "session_id": "1e54960d-4826-4b3a-af25-550a1bc45406",
        "tools": [],
        "mcp_servers": [],
    }
    log.write_text(json.dumps(init_event) + "\n")

    result = extract_claude_session_id(log)
    assert result == "1e54960d-4826-4b3a-af25-550a1bc45406"


def test_extract_claude_session_id_empty_file(tmp_path: Path) -> None:
    """Returns None for an empty log file."""
    log = tmp_path / "empty.log"
    log.write_text("")

    assert extract_claude_session_id(log) is None


def test_extract_claude_session_id_bad_json(tmp_path: Path) -> None:
    """Returns None when the first line is not valid JSON."""
    log = tmp_path / "bad.log"
    log.write_text("this is not json\n")

    assert extract_claude_session_id(log) is None


def test_extract_claude_session_id_wrong_type(tmp_path: Path) -> None:
    """Returns None when type/subtype don't match the init event."""
    log = tmp_path / "wrong.log"
    event = {"type": "assistant", "subtype": "text", "session_id": "abc"}
    log.write_text(json.dumps(event) + "\n")

    assert extract_claude_session_id(log) is None


def test_extract_claude_session_id_missing_session_id(tmp_path: Path) -> None:
    """Returns None when init event has no session_id field."""
    log = tmp_path / "no_sid.log"
    event = {"type": "system", "subtype": "init"}
    log.write_text(json.dumps(event) + "\n")

    assert extract_claude_session_id(log) is None


def test_extract_claude_session_id_missing_file() -> None:
    """Returns None when the log file doesn't exist."""
    assert extract_claude_session_id(Path("/nonexistent/session.log")) is None


def test_extract_claude_session_id_empty_session_id(tmp_path: Path) -> None:
    """Returns None when session_id is an empty string (falsy)."""
    log = tmp_path / "empty_sid.log"
    event = {"type": "system", "subtype": "init", "session_id": ""}
    log.write_text(json.dumps(event) + "\n")

    assert extract_claude_session_id(log) is None
