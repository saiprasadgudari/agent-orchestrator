"""Tests for lib.http_server — API endpoints, log parsing, and session history.

Spins up a real HTTP server on a random port with a mock listener,
then validates response structure for health, sessions, history,
and history-events endpoints.
"""

from __future__ import annotations

import itertools
import json
import os
import threading
import time
from collections import deque
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

import pytest

from lib.http_server import (
    _fixed_dir_sizes,
    _fixed_dir_sizes_lock,
    _Handler,
    _workspace_sizes,
    _workspace_sizes_lock,
)
from lib.log_parser import parse_log_full, parse_log_incremental
from lib.session_history import (
    get_recent_sessions,
    get_session_by_session_id,
    get_session_count,
    init_session_db,
    record_session,
)

# ── Mock Listener ───────────────────────────────────────────────────────


class _MockProcess:
    """Simulates a subprocess.Popen with a configurable poll result."""

    def __init__(self, alive: bool = True) -> None:
        self._alive = alive
        self.pid = os.getpid()

    def poll(self):
        return None if self._alive else 0


class _NotRunningScheduler:
    running = False

    def get_jobs(self):
        raise AssertionError("stopped scheduler should not be queried")


def _make_mock_listener(active: int = 0, queued: int = 0, db_path: str = "",
                         log_dir: Path | None = None,
                         workspaces_dir: Path | None = None) -> SimpleNamespace:
    """Build a mock listener with the attributes the handler expects."""
    sessions = {}
    for i in range(active):
        key = (f"stream-{i}", f"topic-{i}")
        log_file = (log_dir / f"session-{i}.jsonl") if log_dir else None
        ws = (workspaces_dir / f"workspace-{i}") if workspaces_dir else Path(f"/tmp/workspace-{i}")
        if workspaces_dir:
            ws.mkdir(parents=True, exist_ok=True)
        sessions[key] = SimpleNamespace(
            stream=f"stream-{i}",
            topic=f"topic-{i}",
            process=_MockProcess(alive=True),
            workspace=ws,
            started_at=time.time() - 300 + i,
            session_id=f"abcdef{i:06x}",
            claude_session_id=f"uuid-{i}",
            log_file=log_file,
            user_email=f"user{i}@test.com",
            trigger_message_id=1000 + i,
            trigger_type="mention",
            trigger_ref=str(1000 + i),
        )

    # Queue items need .stream, .topic, .user_email, .queued_at attributes
    queue_items = deque()
    for i in range(queued):
        queue_items.append(SimpleNamespace(
            stream=f"q-stream-{i}",
            topic=f"q-topic-{i}",
            user_email=f"queued{i}@test.com",
            queued_at=time.time() - 60,
        ))

    _workspaces_path = workspaces_dir or Path("/tmp/workspaces-mock")
    mock = SimpleNamespace(
        active_sessions=sessions,
        sessions_lock=threading.Lock(),
        queue=queue_items,
        scheduler=None,
        session_history_db=db_path,
        started_at=time.time() - 120,
        client=SimpleNamespace(base_url="https://chat.example.com/api/"),
        config=SimpleNamespace(workspaces_path=_workspaces_path),
    )
    # _active_count_locked is called by /health under sessions_lock
    mock._active_count_locked = lambda: sum(
        1
        for s in sessions.values()
        if s.process is None or s.process.poll() is None
    )
    return mock


def _write_log_file(path: Path, lines: list[dict]) -> None:
    """Write JSONL lines to a log file."""
    with open(path, "w") as f:
        for line in lines:
            f.write(json.dumps(line) + "\n")


def _make_sample_log_lines(model: str = "claude-opus-4-6", num_tools: int = 3) -> list[dict]:
    """Generate realistic JSONL log lines with system init, tool calls, and result."""
    lines = []
    # System init
    lines.append({
        "type": "system",
        "subtype": "init",
        "model": model,
        "claude_code_version": "1.0.42",
        "mcp_servers": [{"name": "chat", "status": "connected"}],
        "tools": [{"name": f"tool_{i}"} for i in range(num_tools + 5)],
        "skills": ["search", "edit"],
    })
    # Assistant turn with tool uses
    content_blocks = []
    for i in range(num_tools):
        content_blocks.append({
            "type": "tool_use",
            "id": f"tu_{i}",
            "name": f"tool_{i}",
            "input": {"path": f"/file_{i}.py"},
        })
    lines.append({
        "type": "assistant",
        "message": {
            "content": content_blocks,
            "model": model,
            "usage": {
                "input_tokens": 1500,
                "output_tokens": 400,
                "cache_read_input_tokens": 800,
                "cache_creation_input_tokens": 200,
            },
        },
    })
    # User turn with tool results
    result_blocks = []
    for i in range(num_tools):
        result_blocks.append({
            "type": "tool_result",
            "tool_use_id": f"tu_{i}",
            "content": f"result for tool_{i}",
            "is_error": i == 1,  # second tool errors
        })
    lines.append({
        "type": "user",
        "message": {"content": result_blocks},
    })
    # Result
    lines.append({
        "type": "result",
        "duration_ms": 45000,
        "num_turns": 3,
        "total_cost_usd": 0.42,
        "duration_api_ms": 30000,
    })
    return lines


# ── Fixtures ────────────────────────────────────────────────────────────


@pytest.fixture()
def server_url(tmp_path):
    """Start a test HTTP server and yield its base URL.

    The listener mock is available at server_url.listener for assertions.
    """
    db_path = str(tmp_path / "session_history.db")
    init_session_db(db_path)
    # Seed the DB with a couple of historical sessions
    now = time.time()
    record_session(
        db_path,
        stream="old-stream", topic="old-topic",
        started_at=now - 3600, ended_at=now - 3500,
        duration_s=100.0, exit_reason="clean",
        input_tokens=2000, output_tokens=800,
    )
    record_session(
        db_path,
        stream="old-stream", topic="old-topic-2",
        started_at=now - 7200, ended_at=now - 7100,
        duration_s=100.0, exit_reason="timeout",
        input_tokens=3000, output_tokens=1200,
    )

    workspaces_dir = tmp_path / "workspaces"
    workspaces_dir.mkdir()
    listener = _make_mock_listener(active=2, queued=1, db_path=db_path,
                                   workspaces_dir=workspaces_dir)

    # Pre-populate background workspace size cache (no bg thread in tests)
    with _workspace_sizes_lock:
        _workspace_sizes.clear()
        for s in listener.active_sessions.values():
            _workspace_sizes.append({
                "session_id": s.session_id,
                "stream": s.stream,
                "topic": s.topic,
                "size_gb": 0.0,
            })

    # Pre-populate fixed dir size cache (no bg thread in tests)
    with _fixed_dir_sizes_lock:
        _fixed_dir_sizes.clear()
        _fixed_dir_sizes["/mock/sandbox/.cache"] = 7.5
        _fixed_dir_sizes["/mock/sandbox/.claude"] = 4.8

    handler_cls = type("TestHandler", (_Handler,), {"listener": listener})
    httpd = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = httpd.server_address[1]

    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    class _UrlInfo:
        base = f"http://127.0.0.1:{port}"
        mock_listener = listener

    yield _UrlInfo()
    httpd.shutdown()
    # Clean up module-level caches
    with _workspace_sizes_lock:
        _workspace_sizes.clear()
    with _fixed_dir_sizes_lock:
        _fixed_dir_sizes.clear()


@pytest.fixture()
def server_with_logs(tmp_path):
    """Server with active sessions that have real log files."""
    db_path = str(tmp_path / "session_history.db")
    init_session_db(db_path)

    now = time.time()
    # Seed 15 history sessions for pagination testing
    for i in range(15):
        record_session(
            db_path,
            stream="hist-stream", topic=f"topic-{i}",
            started_at=now - (i + 1) * 3600,
            ended_at=now - (i + 1) * 3600 + 100,
            duration_s=100.0, exit_reason="clean",
            input_tokens=1000 * (i + 1), output_tokens=500 * (i + 1),
            session_id=f"aabb{i:08x}",
            log_file=str(tmp_path / f"hist-{i}.jsonl"),
        )

    # Write a real log file for the first history session
    _write_log_file(
        tmp_path / "hist-0.jsonl",
        _make_sample_log_lines(model="claude-opus-4-6", num_tools=5),
    )

    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    # Create log files for active sessions
    for i in range(2):
        log_path = log_dir / f"session-{i}.jsonl"
        _write_log_file(log_path, _make_sample_log_lines(
            model="claude-sonnet-4-5-20250929" if i == 0 else "claude-opus-4-6",
            num_tools=3 + i * 2,
        ))

    workspaces_dir = tmp_path / "workspaces"
    workspaces_dir.mkdir()
    listener = _make_mock_listener(active=2, queued=0, db_path=db_path, log_dir=log_dir,
                                   workspaces_dir=workspaces_dir)

    handler_cls = type("TestHandler", (_Handler,), {"listener": listener})
    httpd = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = httpd.server_address[1]

    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    info = SimpleNamespace(
        base=f"http://127.0.0.1:{port}",
        mock_listener=listener,
        db_path=db_path,
        tmp_path=tmp_path,
    )
    yield info
    httpd.shutdown()


# ── GET /health ─────────────────────────────────────────────────────────


def test_health_returns_json(server_url) -> None:
    """GET /health returns a valid JSON response."""
    resp = urlopen(f"{server_url.base}/health")
    assert resp.status == 200
    body = json.loads(resp.read())
    assert body["status"] == "ok"


def test_health_reports_sessions(server_url) -> None:
    """GET /health includes session counts under nested key."""
    body = json.loads(urlopen(f"{server_url.base}/health").read())
    assert body["sessions"]["active"] == 2
    assert body["sessions"]["queued"] == 1
    assert body["sessions"]["scheduled"] == 0
    assert body["sessions"]["total"] == 2  # from seeded DB


def test_health_reports_uptime(server_url) -> None:
    """GET /health includes a positive uptime value."""
    body = json.loads(urlopen(f"{server_url.base}/health").read())
    assert body["uptime"] > 0


def test_health_reports_disk_metrics(server_url) -> None:
    """GET /health includes disk usage with per-workspace sizes."""
    body = json.loads(urlopen(f"{server_url.base}/health").read())
    assert "disk" in body
    assert body["disk"]["total_gb"] > 0
    assert body["disk"]["free_gb"] > 0
    # Two active sessions → two workspace entries
    assert len(body["disk"]["workspaces"]) == 2
    ws = body["disk"]["workspaces"][0]
    assert "session_id" in ws
    assert "stream" in ws
    assert "topic" in ws
    assert "size_gb" in ws
    # used_gb is the sum of all workspace size_gb
    assert "used_gb" in body["disk"]
    assert isinstance(body["disk"]["used_gb"], (int, float))


def test_health_reports_memory_metrics(server_url) -> None:
    """GET /health includes memory stats with available (not just free)."""
    body = json.loads(urlopen(f"{server_url.base}/health").read())
    assert "memory" in body
    assert body["memory"]["total_gb"] > 0
    assert body["memory"]["available_gb"] > 0
    assert "tokens" not in body


def test_health_reports_system_dir_metrics(server_url) -> None:
    """GET /health includes system directory sizes nested under disk."""
    body = json.loads(urlopen(f"{server_url.base}/health").read())
    assert "system_gb" in body["disk"]
    assert body["disk"]["system_gb"]["/mock/sandbox/.cache"] == 7.5
    assert body["disk"]["system_gb"]["/mock/sandbox/.claude"] == 4.8


# ── Scheduler readiness ─────────────────────────────────────────────────


def test_scheduled_list_returns_503_until_scheduler_started(server_url) -> None:
    """GET /scheduled does not query APScheduler before it has started."""
    from urllib.error import HTTPError

    server_url.mock_listener.scheduler = _NotRunningScheduler()

    with pytest.raises(HTTPError) as exc_info:
        urlopen(f"{server_url.base}/scheduled")

    assert exc_info.value.code == 503
    body = json.loads(exc_info.value.read())
    assert body["error"] == "scheduler starting"


def test_scheduled_create_returns_503_until_scheduler_started(server_url) -> None:
    """POST /scheduled is gated while APScheduler jobs are still pending."""
    from urllib.error import HTTPError
    from urllib.request import Request

    server_url.mock_listener.scheduler = _NotRunningScheduler()
    req = Request(
        f"{server_url.base}/scheduled",
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    with pytest.raises(HTTPError) as exc_info:
        urlopen(req)

    assert exc_info.value.code == 503
    body = json.loads(exc_info.value.read())
    assert body["error"] == "scheduler starting"


def test_scheduled_delete_returns_503_until_scheduler_started(server_url) -> None:
    """DELETE /scheduled/{id} is gated while APScheduler has not started."""
    from urllib.error import HTTPError
    from urllib.request import Request

    server_url.mock_listener.scheduler = _NotRunningScheduler()
    req = Request(
        f"{server_url.base}/scheduled/fake-job-id",
        method="DELETE",
    )

    with pytest.raises(HTTPError) as exc_info:
        urlopen(req)

    assert exc_info.value.code == 503
    body = json.loads(exc_info.value.read())
    assert body["error"] == "scheduler starting"


def test_scheduled_update_returns_503_until_scheduler_started(server_url) -> None:
    """PUT /scheduled/{id} is gated while APScheduler has not started."""
    from urllib.error import HTTPError
    from urllib.request import Request

    server_url.mock_listener.scheduler = _NotRunningScheduler()
    req = Request(
        f"{server_url.base}/scheduled/fake-job-id",
        data=b'{"prompt": "test"}',
        headers={"Content-Type": "application/json"},
        method="PUT",
    )

    with pytest.raises(HTTPError) as exc_info:
        urlopen(req)

    assert exc_info.value.code == 503
    body = json.loads(exc_info.value.read())
    assert body["error"] == "scheduler starting"


def test_health_scheduled_count_zero_when_scheduler_not_running(server_url) -> None:
    """/health reports scheduled_tasks=0 when scheduler exists but not started."""
    server_url.mock_listener.scheduler = _NotRunningScheduler()

    resp = urlopen(f"{server_url.base}/health")
    body = json.loads(resp.read())

    assert body["sessions"]["scheduled"] == 0


# ── 404 ─────────────────────────────────────────────────────────────────


def test_get_unknown_path_returns_404(server_url) -> None:
    """GET on an unknown path returns 404."""
    from urllib.error import HTTPError

    with pytest.raises(HTTPError) as exc_info:
        urlopen(f"{server_url.base}/unknown")
    assert exc_info.value.code == 404


# ── GET /sessions — tool_count optimization (test plan §10) ─────────────


def test_sessions_returns_tool_count_not_tool_chain(server_with_logs) -> None:
    """GET /sessions returns tool_count (int), NOT tool_chain (array).

    This validates the optimization: the list API sends only the count
    for efficiency; the detail API sends the full chain.
    """
    body = json.loads(urlopen(f"{server_with_logs.base}/sessions").read())
    for sess in body["active_sessions"]:
        # tool_count must be an integer
        assert isinstance(sess["tool_count"], int), \
            f"tool_count should be int, got {type(sess['tool_count'])}"
        # tool_chain should NOT be present in list response
        assert "tool_chain" not in sess, \
            "tool_chain should not appear in /sessions list (only in detail)"


def test_sessions_tool_count_matches_log(server_with_logs) -> None:
    """tool_count in /sessions matches the number of tools in the log file."""
    body = json.loads(urlopen(f"{server_with_logs.base}/sessions").read())
    sessions = sorted(body["active_sessions"], key=lambda s: s["topic"])
    # session-0 has 3 tools, session-1 has 5 tools (from _make_sample_log_lines)
    assert sessions[0]["tool_count"] == 3
    assert sessions[1]["tool_count"] == 5


def test_sessions_have_model_field(server_with_logs) -> None:
    """Active sessions in /sessions include the model string."""
    body = json.loads(urlopen(f"{server_with_logs.base}/sessions").read())
    for sess in body["active_sessions"]:
        assert sess["model"], f"model should be non-empty for session {sess['topic']}"
        assert "claude" in sess["model"]


def test_sessions_default_tool_count_zero_without_log(server_url) -> None:
    """Sessions without log files default to tool_count=0."""
    body = json.loads(urlopen(f"{server_url.base}/sessions").read())
    for sess in body["active_sessions"]:
        assert sess["tool_count"] == 0


# ── GET /sessions/{stream}/{topic} — detail with tool_chain ─────────────


def test_session_detail_returns_tool_chain(server_with_logs) -> None:
    """GET /sessions/{s}/{t} returns full tool_chain array (not just count)."""
    body = json.loads(
        urlopen(f"{server_with_logs.base}/sessions/stream-0/topic-0").read()
    )
    assert isinstance(body["tool_chain"], list)
    assert len(body["tool_chain"]) == 3
    assert body["tool_chain"][0] == "tool_0"


def test_session_detail_includes_cache_tokens(server_with_logs) -> None:
    """Detail API includes cache_read_tokens and cache_creation_tokens."""
    body = json.loads(
        urlopen(f"{server_with_logs.base}/sessions/stream-0/topic-0").read()
    )
    assert body["cache_read_tokens"] == 800
    assert body["cache_creation_tokens"] == 200


def test_session_detail_includes_tool_errors(server_with_logs) -> None:
    """Detail API includes tool_errors count from is_error tool results."""
    body = json.loads(
        urlopen(f"{server_with_logs.base}/sessions/stream-0/topic-0").read()
    )
    # One tool result has is_error=True in _make_sample_log_lines
    assert body["tool_errors"] == 1


def test_session_detail_includes_recent_events(server_with_logs) -> None:
    """Detail API includes recent_events with tool_use and tool_result kinds."""
    body = json.loads(
        urlopen(f"{server_with_logs.base}/sessions/stream-0/topic-0").read()
    )
    events = body["recent_events"]
    kinds = {e["kind"] for e in events}
    assert "session_init" in kinds
    assert "tool_use" in kinds
    assert "tool_result" in kinds


# ── GET /history — pagination (test plan §4 + §10) ──────────────────────


def test_history_returns_sessions_and_total(server_with_logs) -> None:
    """GET /history returns {sessions: [...], total: N} structure."""
    body = json.loads(urlopen(f"{server_with_logs.base}/history").read())
    assert "sessions" in body
    assert "total" in body
    assert isinstance(body["sessions"], list)
    assert isinstance(body["total"], int)
    assert body["total"] == 15  # we seeded 15 history sessions


def test_history_default_page_size(server_with_logs) -> None:
    """Default /history returns at most 10 sessions (page size)."""
    body = json.loads(urlopen(f"{server_with_logs.base}/history").read())
    assert len(body["sessions"]) == 10
    assert body["total"] == 15  # total is full count, not loaded count


def test_history_pagination_with_offset(server_with_logs) -> None:
    """GET /history?offset=10 returns the remaining sessions."""
    body = json.loads(urlopen(f"{server_with_logs.base}/history?offset=10").read())
    assert len(body["sessions"]) == 5  # 15 total, offset 10 → 5 remaining
    assert body["total"] == 15


def test_history_offset_beyond_total(server_with_logs) -> None:
    """Offset beyond total returns empty list but correct total."""
    body = json.loads(urlopen(f"{server_with_logs.base}/history?offset=100").read())
    assert len(body["sessions"]) == 0
    assert body["total"] == 15


def test_history_sessions_have_required_fields(server_with_logs) -> None:
    """History sessions include all expected fields."""
    body = json.loads(urlopen(f"{server_with_logs.base}/history").read())
    for sess in body["sessions"]:
        assert "id" in sess
        assert "stream" in sess
        assert "topic" in sess
        assert "started_at" in sess
        assert "ended_at" in sess
        assert "duration_s" in sess
        assert "exit_reason" in sess
        assert "input_tokens" in sess
        assert "output_tokens" in sess
        assert "session_id" in sess


def test_history_no_duplicates_across_pages(server_with_logs) -> None:
    """Sessions across pages have no overlapping IDs."""
    page1 = json.loads(urlopen(f"{server_with_logs.base}/history").read())
    page2 = json.loads(urlopen(f"{server_with_logs.base}/history?offset=10").read())
    ids1 = {s["id"] for s in page1["sessions"]}
    ids2 = {s["id"] for s in page2["sessions"]}
    assert ids1.isdisjoint(ids2), "Pages should not have overlapping IDs"


# ── GET /history/{id}/events — tool chain and model (test plan §6) ──────


def test_history_events_returns_events_and_model(server_with_logs) -> None:
    """GET /history/{id}/events returns events, model, and token counts."""
    # Get the first history session's DB id
    hist = json.loads(urlopen(f"{server_with_logs.base}/history").read())
    first_sess = hist["sessions"][0]
    hid = first_sess["id"]

    body = json.loads(
        urlopen(f"{server_with_logs.base}/history/{hid}/events").read()
    )
    assert "events" in body
    assert "model" in body
    assert "turns" in body
    assert "input_tokens" in body
    assert "output_tokens" in body
    assert "cache_read_tokens" in body
    assert "tool_errors" in body
    assert "result_data" in body


def test_history_events_has_tool_use_events(server_with_logs) -> None:
    """Events include tool_use entries the client uses to build tool_chain."""
    hist = json.loads(urlopen(f"{server_with_logs.base}/history").read())
    # Find the session with a log file (topic-0 was at ended_at = now - 3600 + 100)
    first = hist["sessions"][0]
    hid = first["id"]

    body = json.loads(
        urlopen(f"{server_with_logs.base}/history/{hid}/events").read()
    )
    tool_events = [e for e in body["events"] if e["kind"] == "tool_use"]
    # The first history session (topic-0) has a log file with 5 tools
    assert len(tool_events) == 5
    assert body["model"] == "claude-opus-4-6"


def test_history_events_without_log_file(server_with_logs) -> None:
    """History sessions without log files return empty events + token counts."""
    hist = json.loads(urlopen(f"{server_with_logs.base}/history").read())
    # Find a session without a log file (topic-1 through topic-14 have nonexistent log paths)
    sess_without_log = None
    for s in hist["sessions"]:
        if s["topic"] != "topic-0":
            sess_without_log = s
            break
    assert sess_without_log is not None

    body = json.loads(
        urlopen(f"{server_with_logs.base}/history/{sess_without_log['id']}/events").read()
    )
    assert body["events"] == []
    assert body["input_tokens"] == sess_without_log["input_tokens"]


# ── GET /history/by-session-id/{sid} — deep-link (test plan §9) ─────────


def test_history_by_session_id_found(server_with_logs) -> None:
    """Deep-link lookup by session_id returns the correct session."""
    body = json.loads(
        urlopen(f"{server_with_logs.base}/history/by-session-id/aabb00000000").read()
    )
    assert body["session_id"] == "aabb00000000"
    assert body["topic"] == "topic-0"


def test_history_by_session_id_not_found(server_with_logs) -> None:
    """Deep-link with unknown session_id returns 404."""
    from urllib.error import HTTPError

    with pytest.raises(HTTPError) as exc_info:
        urlopen(f"{server_with_logs.base}/history/by-session-id/deadbeef0000")
    assert exc_info.value.code == 404


def test_history_by_session_id_bad_format(server_with_logs) -> None:
    """Deep-link with invalid format returns 400."""
    from urllib.error import HTTPError

    with pytest.raises(HTTPError) as exc_info:
        urlopen(f"{server_with_logs.base}/history/by-session-id/xyz")
    assert exc_info.value.code == 400


# ── Log parser — tool_count and model extraction (test plan §1 + §5) ────


def test_parse_log_incremental_tool_chain(tmp_path) -> None:
    """Incremental parser builds tool_chain from tool_use blocks."""
    log_path = tmp_path / "test.jsonl"
    _write_log_file(log_path, _make_sample_log_lines(num_tools=7))

    state = parse_log_incremental(str(log_path))
    assert len(state.tool_chain) == 7
    assert state.tool_chain[0] == "tool_0"
    assert state.tool_chain[6] == "tool_6"


def test_parse_log_incremental_model(tmp_path) -> None:
    """Incremental parser captures model from system event."""
    log_path = tmp_path / "test.jsonl"
    _write_log_file(log_path, _make_sample_log_lines(model="claude-opus-4-6"))

    state = parse_log_incremental(str(log_path))
    assert state.model == "claude-opus-4-6"


def test_parse_log_incremental_tool_errors(tmp_path) -> None:
    """Incremental parser counts tool errors from is_error results."""
    log_path = tmp_path / "test.jsonl"
    _write_log_file(log_path, _make_sample_log_lines(num_tools=3))

    state = parse_log_incremental(str(log_path))
    # _make_sample_log_lines sets is_error=True on the second tool result
    assert state.tool_errors == 1


def test_parse_log_incremental_tokens(tmp_path) -> None:
    """Incremental parser accumulates token counts."""
    log_path = tmp_path / "test.jsonl"
    _write_log_file(log_path, _make_sample_log_lines())

    state = parse_log_incremental(str(log_path))
    assert state.input_tokens == 1500
    assert state.output_tokens == 400
    assert state.cache_read_tokens == 800
    assert state.cache_creation_tokens == 200


def test_parse_log_full_returns_all_events(tmp_path) -> None:
    """Full parser returns all events (unbounded, not capped like incremental)."""
    log_path = tmp_path / "test.jsonl"
    _write_log_file(log_path, _make_sample_log_lines(num_tools=5))

    state = parse_log_full(str(log_path))
    # session_init + 5 tool_use + 5 tool_result = 11 events
    assert len(state.recent_events) == 11
    kinds = [e["kind"] for e in state.recent_events]
    assert kinds[0] == "session_init"
    assert kinds.count("tool_use") == 5
    assert kinds.count("tool_result") == 5


def test_parse_log_full_model(tmp_path) -> None:
    """Full parser extracts model correctly."""
    log_path = tmp_path / "test.jsonl"
    _write_log_file(log_path, _make_sample_log_lines(model="claude-sonnet-4-5-20250929"))

    state = parse_log_full(str(log_path))
    assert state.model == "claude-sonnet-4-5-20250929"


def test_parse_log_full_result_data(tmp_path) -> None:
    """Full parser captures result_data from the result event."""
    log_path = tmp_path / "test.jsonl"
    _write_log_file(log_path, _make_sample_log_lines())

    state = parse_log_full(str(log_path))
    assert state.result_data["total_cost_usd"] == 0.42
    assert state.result_data["duration_ms"] == 45000


def test_parse_log_empty_file(tmp_path) -> None:
    """Parser handles empty log file gracefully."""
    log_path = tmp_path / "empty.jsonl"
    log_path.touch()

    state = parse_log_full(str(log_path))
    assert state.turn_count == 0
    assert len(state.tool_chain) == 0
    assert state.model == ""


def test_parse_log_missing_file(tmp_path) -> None:
    """Parser handles missing log file gracefully."""
    state = parse_log_incremental(str(tmp_path / "nonexistent.jsonl"))
    assert state.turn_count == 0
    assert state.model == ""


def test_parse_log_session_init_event_has_tool_count(tmp_path) -> None:
    """session_init event in recent_events includes tool_count."""
    log_path = tmp_path / "test.jsonl"
    _write_log_file(log_path, _make_sample_log_lines(num_tools=4))

    state = parse_log_full(str(log_path))
    init_events = [e for e in state.recent_events if e["kind"] == "session_init"]
    assert len(init_events) == 1
    # tool_count in session_init is the count of ALL tools from system event
    # (num_tools + 5 extra in _make_sample_log_lines)
    assert init_events[0]["tool_count"] == 9


# ── Session history DB — pagination (test plan §4) ──────────────────────


def test_get_session_count(tmp_path) -> None:
    """get_session_count returns total number of recorded sessions."""
    db_path = str(tmp_path / "test.db")
    init_session_db(db_path)

    assert get_session_count(db_path) == 0

    now = time.time()
    for i in range(5):
        record_session(
            db_path, stream="s", topic=f"t-{i}",
            started_at=now - i * 100, ended_at=now - i * 100 + 50,
            duration_s=50.0, exit_reason="clean",
            input_tokens=100, output_tokens=50,
        )

    assert get_session_count(db_path) == 5


def test_get_recent_sessions_pagination(tmp_path) -> None:
    """get_recent_sessions respects limit and offset."""
    db_path = str(tmp_path / "test.db")
    init_session_db(db_path)

    now = time.time()
    for i in range(25):
        record_session(
            db_path, stream="s", topic=f"t-{i}",
            started_at=now - i * 100, ended_at=now - i * 100 + 50,
            duration_s=50.0, exit_reason="clean",
            input_tokens=100, output_tokens=50,
            session_id=f"sid{i:04x}",
        )

    # First page
    page1 = get_recent_sessions(db_path, limit=10, offset=0)
    assert len(page1) == 10

    # Second page
    page2 = get_recent_sessions(db_path, limit=10, offset=10)
    assert len(page2) == 10

    # Third page (remainder)
    page3 = get_recent_sessions(db_path, limit=10, offset=20)
    assert len(page3) == 5

    # No overlap
    all_ids = [s["id"] for s in page1 + page2 + page3]
    assert len(all_ids) == len(set(all_ids)), "Pages should not overlap"

    # Ordered by ended_at DESC
    for page in [page1, page2, page3]:
        for a, b in itertools.pairwise(page):
            assert a["ended_at"] >= b["ended_at"], "Should be ordered newest first"


def test_get_session_by_session_id(tmp_path) -> None:
    """get_session_by_session_id returns the correct session."""
    db_path = str(tmp_path / "test.db")
    init_session_db(db_path)

    now = time.time()
    record_session(
        db_path, stream="s", topic="t",
        started_at=now, ended_at=now + 50,
        duration_s=50.0, exit_reason="clean",
        input_tokens=100, output_tokens=50,
        session_id="abcdef012345",
    )

    result = get_session_by_session_id(db_path, "abcdef012345")
    assert result is not None
    assert result["session_id"] == "abcdef012345"

    assert get_session_by_session_id(db_path, "000000000000") is None
