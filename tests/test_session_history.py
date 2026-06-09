"""Tests for lib.session_history — SQLite session persistence."""

from __future__ import annotations

import os
import time

import pytest

from lib.session_history import (
    get_recent_sessions,
    get_session_by_id,
    get_session_count,
    init_session_db,
    record_session,
)


@pytest.fixture()
def db_path(tmp_path):
    """Return a path to a fresh temporary DB file."""
    return str(tmp_path / "session_history.db")


def test_init_creates_table(db_path) -> None:
    """init_session_db creates the table without error, even if called twice."""
    init_session_db(db_path)
    init_session_db(db_path)  # idempotent
    assert os.path.exists(db_path)


def test_record_and_query(db_path) -> None:
    """Inserting a session and querying returns correct count."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="general",
        topic="test-topic",
        started_at=now - 60,
        ended_at=now,
        duration_s=60.0,
        exit_reason="clean",
        input_tokens=500,
        output_tokens=200,
    )

    assert get_session_count(db_path) == 1


def test_multiple_sessions(db_path) -> None:
    """Multiple inserts accumulate correctly."""
    init_session_db(db_path)

    now = time.time()
    for i in range(3):
        record_session(
            db_path,
            stream="stream",
            topic=f"topic-{i}",
            started_at=now - 120,
            ended_at=now,
            duration_s=120.0,
            exit_reason="clean",
            input_tokens=100 * (i + 1),
            output_tokens=50 * (i + 1),
        )

    assert get_session_count(db_path) == 3


def test_empty_db(db_path) -> None:
    """An empty DB returns zero count."""
    init_session_db(db_path)
    assert get_session_count(db_path) == 0


# ── New column tests (claude_session_id, workspace_path) ──────────────


def test_record_session_with_new_columns(db_path) -> None:
    """record_session stores claude_session_id and workspace_path."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="eng",
        topic="deploy",
        started_at=now - 90,
        ended_at=now,
        duration_s=90.0,
        exit_reason="clean",
        input_tokens=1000,
        output_tokens=400,
        session_id="abcdef012345",
        claude_session_id="1e54960d-4826-4b3a-af25-550a1bc45406",
        workspace_path="/tmp/workspaces/abcdef012345",
    )

    sessions = get_recent_sessions(db_path, limit=1)
    assert len(sessions) == 1
    s = sessions[0]
    assert s["session_id"] == "abcdef012345"
    assert s["claude_session_id"] == "1e54960d-4826-4b3a-af25-550a1bc45406"
    assert s["workspace_path"] == "/tmp/workspaces/abcdef012345"


def test_record_session_new_columns_default_empty(db_path) -> None:
    """New columns default to empty string when not provided."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="eng",
        topic="test",
        started_at=now - 30,
        ended_at=now,
        duration_s=30.0,
        exit_reason="clean",
        input_tokens=100,
        output_tokens=50,
    )

    sessions = get_recent_sessions(db_path, limit=1)
    s = sessions[0]
    assert s["claude_session_id"] == ""
    assert s["workspace_path"] == ""


# ── get_recent_sessions tests ─────────────────────────────────────────


def test_get_recent_sessions_ordering(db_path) -> None:
    """Sessions are returned newest-first."""
    init_session_db(db_path)

    now = time.time()
    for i in range(3):
        record_session(
            db_path,
            stream="stream",
            topic=f"topic-{i}",
            started_at=now - 120 + i * 10,
            ended_at=now - 60 + i * 10,
            duration_s=60.0,
            exit_reason="clean",
            input_tokens=100,
            output_tokens=50,
            session_id=f"sess{i:08d}",
        )

    sessions = get_recent_sessions(db_path, limit=10)
    assert len(sessions) == 3
    # newest (highest ended_at) first
    assert sessions[0]["topic"] == "topic-2"
    assert sessions[1]["topic"] == "topic-1"
    assert sessions[2]["topic"] == "topic-0"


def test_get_recent_sessions_limit(db_path) -> None:
    """Limit parameter restricts result count."""
    init_session_db(db_path)

    now = time.time()
    for i in range(5):
        record_session(
            db_path,
            stream="s",
            topic=f"t-{i}",
            started_at=now,
            ended_at=now + i,
            duration_s=0.0,
            exit_reason="clean",
            input_tokens=0,
            output_tokens=0,
        )

    sessions = get_recent_sessions(db_path, limit=2)
    assert len(sessions) == 2


def test_get_recent_sessions_all_fields(db_path) -> None:
    """Returned dict contains all expected keys."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="eng",
        topic="deploy",
        started_at=now - 60,
        ended_at=now,
        duration_s=60.0,
        exit_reason="clean",
        input_tokens=500,
        output_tokens=200,
        log_file="/tmp/session.log",
        user_email="dev@example.com",
        session_id="aabbcc112233",
        claude_session_id="uuid-here",
        workspace_path="/tmp/ws/aabbcc112233",
    )

    sessions = get_recent_sessions(db_path, limit=1)
    s = sessions[0]
    expected_keys = {
        "id", "stream", "topic", "started_at", "ended_at", "duration_s",
        "exit_reason", "input_tokens", "output_tokens", "log_file",
        "user_email", "session_id", "claude_session_id", "workspace_path",
        "total_cost_usd", "duration_api_ms", "trigger_message_id",
        "oauth_email", "trigger_type", "trigger_ref", "model",
    }
    assert set(s.keys()) == expected_keys
    assert s["stream"] == "eng"
    assert s["log_file"] == "/tmp/session.log"
    assert s["user_email"] == "dev@example.com"


# ── get_session_by_id tests ──────────────────────────────────────────


def test_get_session_by_id_found(db_path) -> None:
    """Retrieves a session by its DB auto-increment id."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="eng",
        topic="test",
        started_at=now - 30,
        ended_at=now,
        duration_s=30.0,
        exit_reason="clean",
        input_tokens=100,
        output_tokens=50,
        session_id="deadbeef1234",
        claude_session_id="some-uuid",
        workspace_path="/tmp/ws/deadbeef1234",
    )

    # First session gets id=1
    result = get_session_by_id(db_path, 1)
    assert result is not None
    assert result["stream"] == "eng"
    assert result["session_id"] == "deadbeef1234"
    assert result["claude_session_id"] == "some-uuid"
    assert result["workspace_path"] == "/tmp/ws/deadbeef1234"


def test_get_session_by_id_not_found(db_path) -> None:
    """Returns None for a non-existent DB id."""
    init_session_db(db_path)
    assert get_session_by_id(db_path, 9999) is None


# ── Migration idempotency tests ──────────────────────────────────────


def test_migration_adds_new_columns(db_path) -> None:
    """init_session_db migrates a DB that was created without new columns."""
    import sqlite3

    # Create a "legacy" table without the new columns
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE session_history (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            stream        TEXT,
            topic         TEXT,
            started_at    REAL,
            ended_at      REAL,
            duration_s    REAL,
            exit_reason   TEXT,
            input_tokens  INTEGER,
            output_tokens INTEGER
        )
    """)
    conn.commit()
    conn.close()

    # Running init should add the missing columns
    init_session_db(db_path)

    # Verify all new columns exist by inserting a full record
    record_session(
        db_path,
        stream="eng",
        topic="migrate-test",
        started_at=time.time() - 10,
        ended_at=time.time(),
        duration_s=10.0,
        exit_reason="clean",
        input_tokens=50,
        output_tokens=25,
        log_file="test.log",
        user_email="test@example.com",
        session_id="migrate12345",
        claude_session_id="uuid-migrate",
        workspace_path="/tmp/ws/migrate",
    )

    s = get_session_by_id(db_path, 1)
    assert s is not None
    assert s["claude_session_id"] == "uuid-migrate"
    assert s["workspace_path"] == "/tmp/ws/migrate"


# ── Cost and timing column tests ──────────────────────────────────────


def test_record_session_with_cost_and_timing(db_path) -> None:
    """record_session stores total_cost_usd and duration_api_ms."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="eng",
        topic="cost-test",
        started_at=now - 120,
        ended_at=now,
        duration_s=120.0,
        exit_reason="clean",
        input_tokens=5000,
        output_tokens=2000,
        session_id="cost12345678",
        total_cost_usd=0.0347,
        duration_api_ms=45200.0,
    )

    sessions = get_recent_sessions(db_path, limit=1)
    s = sessions[0]
    assert s["total_cost_usd"] == pytest.approx(0.0347)
    assert s["duration_api_ms"] == pytest.approx(45200.0)


def test_record_session_cost_defaults_to_none(db_path) -> None:
    """Cost and timing columns default to None when not provided."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="eng",
        topic="no-cost",
        started_at=now - 10,
        ended_at=now,
        duration_s=10.0,
        exit_reason="clean",
        input_tokens=100,
        output_tokens=50,
    )

    sessions = get_recent_sessions(db_path, limit=1)
    s = sessions[0]
    assert s["total_cost_usd"] is None
    assert s["duration_api_ms"] is None


def test_get_session_by_id_includes_cost(db_path) -> None:
    """get_session_by_id returns cost and timing fields."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="eng",
        topic="by-id-cost",
        started_at=now - 60,
        ended_at=now,
        duration_s=60.0,
        exit_reason="clean",
        input_tokens=300,
        output_tokens=100,
        total_cost_usd=0.125,
        duration_api_ms=30000.0,
    )

    result = get_session_by_id(db_path, 1)
    assert result is not None
    assert result["total_cost_usd"] == pytest.approx(0.125)
    assert result["duration_api_ms"] == pytest.approx(30000.0)


# ── Duplicate session_id (resume) tests ─────────────────────────────


def test_record_session_duplicate_updates_exit_reason(db_path) -> None:
    """Resumed session with same session_id updates the existing row."""
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path,
        stream="eng",
        topic="resume-test",
        started_at=now - 120,
        ended_at=now - 60,
        duration_s=60.0,
        exit_reason="reboot",
        input_tokens=100,
        output_tokens=50,
        session_id="test-resume-uuid",
        total_cost_usd=0.10,
    )

    record_session(
        db_path,
        stream="eng",
        topic="resume-test",
        started_at=now - 60,
        ended_at=now,
        duration_s=60.0,
        exit_reason="clean",
        input_tokens=200,
        output_tokens=80,
        session_id="test-resume-uuid",
        total_cost_usd=0.15,
    )

    assert get_session_count(db_path) == 1
    result = get_session_by_id(db_path, 1)
    assert result is not None
    assert result["exit_reason"] == "clean"
    assert result["ended_at"] == pytest.approx(now, abs=1)
    assert result["input_tokens"] == 300
    assert result["output_tokens"] == 130
    assert result["total_cost_usd"] == pytest.approx(0.25)


def test_record_session_empty_id_allows_duplicates(db_path) -> None:
    """Empty session_id bypasses UNIQUE — multiple rows allowed."""
    init_session_db(db_path)

    now = time.time()
    for _ in range(2):
        record_session(
            db_path,
            stream="eng",
            topic="no-id",
            started_at=now - 60,
            ended_at=now,
            duration_s=60.0,
            exit_reason="clean",
            input_tokens=10,
            output_tokens=5,
        )

    assert get_session_count(db_path) == 2
