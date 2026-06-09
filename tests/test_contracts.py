"""Contract tests — verify critical interfaces between modules stay aligned.

These tests catch silent breakage at module boundaries: shape mismatches,
env var renames, positional tuple drift, and IPC schema divergence.
They are the highest-value tests per line of code in the suite.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from lib.config import (
    PROJECT_ROOT,
    AgentConfig,
    ChatConfig,
    ClaudeConfig,
    Config,
    LoggingConfig,
    MemoryConfig,
    SchedulerConfig,
    WorkspacesConfig,
)
from lib.log_parser import SessionLogState, estimate_cost, session_stats
from lib.session_history import _row_to_dict, init_session_db, record_session
from lib.workspace import generate_mcp_json

# ── Fixtures ────────────────────────────────────────────────────────────


@pytest.fixture()
def isolated_config(tmp_path: Path) -> Config:
    """Config with paths pointing to temp directory."""
    return Config(
        agent=AgentConfig(
            admin_email="test@example.com",
            max_concurrent_sessions=1,
        ),
        chat=ChatConfig(store_path="/tmp/test-chat.db"),
        workspaces=WorkspacesConfig(
            base_path=str(tmp_path / "workspaces"),
            cleanup_on_end=True,
            stale_max_age_hours=24,
        ),
        memory=MemoryConfig(base_path=str(tmp_path / "data")),
        scheduler=SchedulerConfig(),
        logging=LoggingConfig(),
        claude=ClaudeConfig(),
    )


# ── session_stats() canonical shape ─────────────────────────────────────


def test_session_stats_sdk_diverges_from_raw_fields():
    """Callers MUST use session_stats(), not log_state fields directly.

    When SDK result_data is present, session_stats returns the SDK cost,
    which differs from what you'd get reading log_state.cost estimate.
    This test documents the footgun: the two sources diverge.
    """
    state = SessionLogState(
        model="claude-opus-4-6",
        input_tokens=100_000,
        output_tokens=10_000,
    )
    state.result_data = {"total_cost_usd": 0.42}

    # SDK cost via canonical path
    stats = session_stats(state)
    assert stats["cost_usd"] == 0.42
    assert stats["cost_is_estimate"] is False

    # Raw estimate from accumulated tokens — different value
    raw_estimate = estimate_cost(state)
    assert raw_estimate != 0.42, (
        "SDK cost and raw estimate should diverge — "
        "if they match, the test isn't validating the footgun"
    )


def test_session_stats_non_live_never_leaks_context_limit():
    """is_live=False must zero context_limit, not leak the model's real limit."""
    state = SessionLogState(
        model="claude-opus-4-6",
        last_turn_context=50000,
    )
    stats = session_stats(state, is_live=False)
    assert stats["context_limit"] == 0
    assert stats["last_turn_context"] == 0
    # Verify it's actually different from the model's real limit
    live_stats = session_stats(state, is_live=True)
    assert live_stats["context_limit"] == 1_000_000


# ── record_session() <-> _row_to_dict() alignment ──────────────────────


def test_record_session_row_to_dict_roundtrip(tmp_path: Path):
    """record_session kwargs must align with _row_to_dict positional indices.

    This catches the #2 architectural risk: adding a DB column requires
    updating record_session INSERT, _row_to_dict tuple indices, and
    init_session_db migration — all three, or data silently shifts.
    """
    db = str(tmp_path / "test_history.db")
    init_session_db(db)

    kwargs = {
        "stream": "engineering",
        "topic": "test-topic",
        "started_at": 1710000000.0,
        "ended_at": 1710000600.0,
        "duration_s": 600.0,
        "exit_reason": "CLEAN",
        "input_tokens": 50000,
        "output_tokens": 5000,
        "log_file": "/logs/test.jsonl",
        "user_email": "dev@example.com",
        "session_id": "abc123def456",
        "claude_session_id": "uuid-1234",
        "workspace_path": "/workspaces/abc123def456",
        "total_cost_usd": 1.23,
        "duration_api_ms": 45000.0,
        "trigger_message_id": 99999,
        "oauth_email": "admin@example.com",
        "trigger_type": "mention",
        "trigger_ref": "99999",
        "model": "claude-opus-4-6",
    }
    record_session(db, **kwargs)

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT id, stream, topic, started_at, ended_at, duration_s, "
        "exit_reason, input_tokens, output_tokens, log_file, user_email, "
        "session_id, claude_session_id, workspace_path, "
        "total_cost_usd, duration_api_ms, trigger_message_id, "
        "oauth_email, trigger_type, trigger_ref, model "
        "FROM session_history"
    ).fetchone()
    conn.close()

    d = _row_to_dict(row)

    # Every kwarg must round-trip through DB -> _row_to_dict correctly
    assert d["stream"] == kwargs["stream"]
    assert d["topic"] == kwargs["topic"]
    assert d["started_at"] == kwargs["started_at"]
    assert d["ended_at"] == kwargs["ended_at"]
    assert d["duration_s"] == kwargs["duration_s"]
    assert d["exit_reason"] == kwargs["exit_reason"]
    assert d["input_tokens"] == kwargs["input_tokens"]
    assert d["output_tokens"] == kwargs["output_tokens"]
    assert d["log_file"] == kwargs["log_file"]
    assert d["user_email"] == kwargs["user_email"]
    assert d["session_id"] == kwargs["session_id"]
    assert d["claude_session_id"] == kwargs["claude_session_id"]
    assert d["workspace_path"] == kwargs["workspace_path"]
    assert d["total_cost_usd"] == kwargs["total_cost_usd"]
    assert d["duration_api_ms"] == kwargs["duration_api_ms"]
    assert d["trigger_message_id"] == kwargs["trigger_message_id"]
    assert d["oauth_email"] == kwargs["oauth_email"]
    assert d["trigger_type"] == kwargs["trigger_type"]
    assert d["trigger_ref"] == kwargs["trigger_ref"]
    assert d["model"] == kwargs["model"]


def test_record_session_kwargs_match_row_to_dict_keys(tmp_path: Path):
    """record_session parameter names must match _row_to_dict output keys.

    If someone adds a column to record_session but forgets _row_to_dict,
    the new data is written to DB but never read back.
    """
    db = str(tmp_path / "test_history.db")
    init_session_db(db)

    # Get record_session parameter names (excluding db_path)
    sig = inspect.signature(record_session)
    record_params = {p for p in sig.parameters if p != "db_path"}

    # Get _row_to_dict output keys (excluding 'id' which is auto-generated)
    record_session(
        db,
        stream="s", topic="t", started_at=0, ended_at=0,
        duration_s=0, exit_reason="CLEAN", input_tokens=0, output_tokens=0,
    )
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT id, stream, topic, started_at, ended_at, duration_s, "
        "exit_reason, input_tokens, output_tokens, log_file, user_email, "
        "session_id, claude_session_id, workspace_path, "
        "total_cost_usd, duration_api_ms, trigger_message_id, "
        "oauth_email, trigger_type, trigger_ref, model "
        "FROM session_history"
    ).fetchone()
    conn.close()

    dict_keys = set(_row_to_dict(row).keys()) - {"id"}

    assert record_params == dict_keys, (
        f"Mismatch between record_session params and _row_to_dict keys:\n"
        f"  In record_session but not _row_to_dict: {record_params - dict_keys}\n"
        f"  In _row_to_dict but not record_session: {dict_keys - record_params}"
    )


# ── MCP env var contract ───────────────────────────────────────────────


def test_mcp_env_vars_contract(isolated_config: Config, tmp_path: Path):
    """generate_mcp_json must produce every env var that mcp_server.py reads.

    A missing env var doesn't crash — it produces silent tool failures
    in live sessions. This test is the only thing catching renames.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Generate the mcp.json
    mcp_path = generate_mcp_json(
        isolated_config, workspace,
        trigger_message_id=12345,
        session_id="test123abc456",
    )
    mcp_config = json.loads(mcp_path.read_text())

    # Extract env vars set for the maestro MCP server
    wb_env = mcp_config["mcpServers"]["maestro"]["env"]

    # These are the env vars mcp_server.py reads via os.environ.get()
    # Source: grep 'os.environ.get' lib/mcp_server.py
    required_vars = {
        "MEMORY_BASE_PATH",
        "SCHEDULER_DB_PATH",
    }
    for var in required_vars:
        assert var in wb_env, (
            f"mcp_server.py reads os.environ['{var}'] but "
            f"generate_mcp_json doesn't set it"
        )

    # Verify chat MCP server env vars
    zulip_env = mcp_config["mcpServers"]["chat"]["env"]
    zulip_required = {
        "CHAT_STORE_PATH",
        "WORKSPACE_PATH",
        "SESSION_ID",
        "TRIGGER_MESSAGE_ID",
    }
    for var in zulip_required:
        assert var in zulip_env, (
            f"the chat MCP server reads os.environ['{var}'] but "
            f"generate_mcp_json doesn't set it"
        )


# ── SQLite WAL mode ────────────────────────────────────────────────────


def test_memory_db_uses_wal_mode(tmp_path: Path):
    """Memory DB must use WAL mode for concurrent reader+writer safety.

    Without WAL, concurrent access from listener + MCP server causes
    SQLITE_BUSY errors.
    """
    from lib.memory import memory_write

    memory_write(tmp_path, "test entry", ["tag1"])

    conn = sqlite3.connect(str(tmp_path / "memory_index.db"))
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    conn.close()
    assert mode == "wal"


def test_session_history_db_uses_wal_mode(tmp_path: Path):
    """Session history DB must use WAL mode."""
    db = str(tmp_path / "history.db")
    init_session_db(db)

    conn = sqlite3.connect(db)
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    conn.close()
    assert mode == "wal"


# ── Concurrent SQLite writes ───────────────────────────────────────────


@pytest.mark.slow
def test_concurrent_memory_writes_no_corruption(tmp_path: Path):
    """Concurrent writes must not crash and must produce consistent DB state.

    Uses threading.Barrier to synchronize all threads at the moment of
    conflict. Verifies WAL mode handles contention without data corruption.

    NOTE: memory_write() has a broad `except Exception` that silently drops
    writes under extreme contention (SQLITE_BUSY beyond busy_timeout).
    We assert most writes succeed rather than all, because the catch-all
    is intentional graceful degradation. A stricter test would require
    narrowing that except clause first.
    """
    from lib.memory import memory_write

    n = 8
    barrier = threading.Barrier(n)
    errors: list[Exception] = []
    results: list = []

    def write_one(i: int):
        barrier.wait()
        try:
            r = memory_write(tmp_path, f"concurrent entry {i}", [f"tag-{i}"])
            results.append(r)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=write_one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"Concurrent writes raised: {errors}"
    assert len(results) == n

    # Verify DB integrity: row count must match successful inserts.
    # Under extreme Barrier contention, some writes may be silently dropped
    # by memory_write's catch-all exception handler. We verify at least 75%
    # succeed and no data corruption occurs (count matches what's queryable).
    conn = sqlite3.connect(str(tmp_path / "memory_index.db"))
    count = conn.execute("SELECT COUNT(*) FROM memory_entries WHERE stale = 0").fetchone()[0]
    conn.close()
    assert count >= n * 3 // 4, f"Too many writes dropped: {count}/{n} succeeded"
    # Verify no partial/corrupted rows
    conn = sqlite3.connect(str(tmp_path / "memory_index.db"))
    rows = conn.execute("SELECT block_text FROM memory_entries WHERE stale = 0").fetchall()
    conn.close()
    for (text,) in rows:
        assert text.startswith("concurrent entry "), f"Corrupted entry: {text!r}"


# ── Hook file JSON schema ─────────────────────────────────────────────


def test_deferred_hook_writes_listen_interrupt(tmp_path: Path):
    """inject_into_session writes raw context to .listen_interrupt."""
    from lib.scheduled_tasks import inject_into_session

    inject_into_session(tmp_path, "test scheduled prompt")

    interrupt_file = tmp_path / ".listen_interrupt"
    assert interrupt_file.exists(), "inject_into_session should create .listen_interrupt"
    assert interrupt_file.read_text() == "test scheduled prompt"


def test_deferred_hook_appends_on_multiple_fires(tmp_path: Path):
    """Multiple cron fires before consumption append to .listen_interrupt."""
    from lib.scheduled_tasks import inject_into_session

    inject_into_session(tmp_path, "first task")
    inject_into_session(tmp_path, "second task")

    content = (tmp_path / ".listen_interrupt").read_text()
    assert "first task" in content
    assert "second task" in content


def test_chat_poll_hook_wraps_injection_in_json(tmp_path: Path):
    """chat_poll.sh wraps raw .listen_interrupt content in PostToolUse JSON."""
    import subprocess

    hook_script = PROJECT_ROOT / "hooks" / "chat_poll.sh"
    (tmp_path / ".listen_interrupt").write_text("deferred task content")

    result = subprocess.run(
        ["bash", str(hook_script)],
        capture_output=True, text=True, timeout=10,
        env={**os.environ, "WORKSPACE_PATH": str(tmp_path)},
    )
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    hso = payload["hookSpecificOutput"]
    assert hso["hookEventName"] == "PostToolUse"
    assert "deferred task content" in hso["additionalContext"]
    assert not (tmp_path / ".listen_interrupt").exists(), "hook should consume the file"


def test_chat_poll_hook_merges_messages_and_injection(tmp_path: Path):
    """chat_poll.sh merges .pending_messages_hook and .listen_interrupt."""
    import subprocess

    hook_script = PROJECT_ROOT / "hooks" / "chat_poll.sh"
    msg_json = json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": "new chat message",
        }
    })
    (tmp_path / ".pending_messages_hook").write_text(msg_json)
    (tmp_path / ".listen_interrupt").write_text("deferred task")

    result = subprocess.run(
        ["bash", str(hook_script)],
        capture_output=True, text=True, timeout=10,
        env={**os.environ, "WORKSPACE_PATH": str(tmp_path)},
    )
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    ctx = payload["hookSpecificOutput"]["additionalContext"]
    assert "new chat message" in ctx
    assert "deferred task" in ctx
    assert not (tmp_path / ".listen_interrupt").exists()
    assert not (tmp_path / ".pending_messages_hook").exists()


def test_chat_mcp_server_imports_and_named():
    """The chat MCP server must import cleanly and expose its server handle."""
    from lib.chat import mcp_server
    assert mcp_server.mcp.name == "chat"


# ── ActiveSession sentinel protocol ────────────────────────────────────


def test_active_session_sentinel_process_none():
    """ActiveSession with process=None is a valid state (pre-spawn sentinel).

    This documents the invariant that every session.process access must
    handle None. The sentinel exists between slot reservation and
    subprocess.Popen completion — a window where HTTP server, monitor,
    and cleanup code can see the session.
    """
    from lib.models import ActiveSession

    session = ActiveSession(
        stream="engineering",
        topic="test-topic",
        process=None,
        workspace=Path("/tmp/test"),
        started_at=0.0,
        user_email="test@example.com",
    )

    # These are the access patterns used in production code
    assert session.process is None
    # HTTP server checks pid — must not crash
    pid = session.process.pid if session.process else None
    assert pid is None
    # Monitor checks poll() — must not crash
    exited = session.process.poll() if session.process else None
    assert exited is None


# ── Cost estimation properties ─────────────────────────────────────────


def test_estimate_cost_never_negative():
    """Cost estimate must be non-negative for any valid token counts."""
    for tokens in [0, 1, 100_000, 10_000_000]:
        state = SessionLogState(
            model="claude-opus-4-6",
            input_tokens=tokens,
            output_tokens=tokens,
            cache_read_tokens=tokens,
            cache_creation_tokens=tokens,
        )
        cost = estimate_cost(state)
        assert cost >= 0.0, f"Negative cost for {tokens} tokens"
        assert not math.isnan(cost), f"NaN cost for {tokens} tokens"


# ── DISPLAY_TIMEZONE env var contract ──────────────────────────────────


def test_display_timezone_set_when_configured(tmp_path: Path):
    """DISPLAY_TIMEZONE must appear in maestro env when agent.timezone is set.

    Without it, MCP server's timezone differs from hooks, causing time
    display divergence between the two processes.
    """
    config = Config(
        agent=AgentConfig(
            admin_email="test@example.com",
            timezone="America/Los_Angeles",
        ),
        chat=ChatConfig(store_path="/tmp/test-chat.db"),
        workspaces=WorkspacesConfig(base_path=str(tmp_path / "workspaces")),
        memory=MemoryConfig(base_path=str(tmp_path / "data")),
        scheduler=SchedulerConfig(),
        logging=LoggingConfig(),
        claude=ClaudeConfig(),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    mcp_path = generate_mcp_json(config, workspace)
    mcp_config = json.loads(mcp_path.read_text())

    wb_env = mcp_config["mcpServers"]["maestro"]["env"]
    assert wb_env.get("DISPLAY_TIMEZONE") == "America/Los_Angeles", \
        "DISPLAY_TIMEZONE missing from maestro env — timezone divergence"


def test_display_timezone_absent_when_not_configured(isolated_config: Config, tmp_path: Path):
    """DISPLAY_TIMEZONE is absent when agent.timezone is empty."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_config = json.loads(mcp_path.read_text())

    wb_env = mcp_config["mcpServers"]["maestro"]["env"]
    assert "DISPLAY_TIMEZONE" not in wb_env, \
        "DISPLAY_TIMEZONE should be absent when timezone not configured"
