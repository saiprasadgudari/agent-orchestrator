"""HTTP server for health checks and live session dashboard.

Runs in a daemon thread.  No external dependencies (uses stdlib
``http.server``).

Endpoints:
    GET  /health              — JSON status with uptime, active sessions, queue depth, disk and memory metrics
    GET  /sessions            — JSON list of active sessions with live stats from log parsing
    GET  /sessions/{s}/{t}    — JSON detail view for a specific session with recent events
    DELETE /sessions/{id}     — Terminate an active session by session_id (?kill GET alias)
    GET  /sessions/{id}?kill  — Terminate via GET (browser/curl convenience)
    GET  /history             — JSON list of recent completed sessions
    GET  /history/{id}/events — JSON timeline events for a completed session (parsed from log file)
    GET  /memory              — JSON list of recent memory entries with metadata
    GET  /memory/search       — Hybrid search across memory entries
    GET  /memory/topics       — JSON list of topic/daily-log files with sizes and entry counts
    GET  /memory/entry/{id}   — Single memory entry detail
    GET  /                    — Auto-refreshing dark-theme HTML dashboard (/?session=ID to deep-link)
    GET  /dashboard           — 301 redirect to / (backwards compat)
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import parse_qs, unquote, urlparse
from zoneinfo import ZoneInfo

import psutil

from lib.log_parser import (
    SessionLogState,
    evict_stale_cache,
    parse_log_full,
    parse_log_incremental,
    session_stats,
)
from lib.memory import _parse_facts_compact, normalize_predicate
from lib.scheduler import (
    add_oneshot_task,
    add_scheduled_task,
    cancel_task,
    execute_scheduled_task_dispatch,
    list_tasks,
    update_scheduled_task,
)
from lib.session_history import (
    VALID_BUCKETS,
    get_recent_sessions,
    get_session_by_id,
    get_session_by_session_id,
    get_session_count,
    get_session_stats,
)

if TYPE_CHECKING:
    from lib.listener import ChatListener

logger = logging.getLogger("maestro")

# Chip preset → days_back. None means "all-time".
_STATS_RANGE_PRESETS: dict[str, int | None] = {
    "30d": 30, "90d": 90, "1y": 365, "all": None,
}


# ── Chat data cache (module-level, shared across requests) ────────────
_chat_cache: dict[str, Any] = {}
_chat_cache_lock = threading.Lock()
_CHAT_CACHE_TTL = 60  # seconds


def _get_cached_chat(key: str) -> Any | None:
    with _chat_cache_lock:
        entry = _chat_cache.get(key)
        if entry and time.time() - entry["ts"] < _CHAT_CACHE_TTL:
            return entry["data"]
    return None


def _set_cached_chat(key: str, data: Any) -> None:
    with _chat_cache_lock:
        _chat_cache[key] = {"data": data, "ts": time.time()}


def _scheduler_running(scheduler: Any) -> bool:
    """Return True once APScheduler has started and loaded its job stores."""
    return bool(getattr(scheduler, "running", False))


def _dir_size_gb(path: str | os.PathLike) -> float:
    """Return total size of *path* in GiB via recursive walk."""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for f in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    return round(total / (1024 ** 3), 2)


# ── Background workspace size collector ────────────────────────────────
_workspace_sizes: list[dict] = []
_workspace_sizes_lock = threading.Lock()
_WORKSPACE_SIZES_INTERVAL = 30  # seconds

_fixed_dir_sizes: dict[str, float] = {}
_fixed_dir_sizes_lock = threading.Lock()
_FIXED_DIRS: tuple[str, ...] = ()  # set once by start_http_server


def _collect_workspace_sizes(listener: ChatListener) -> None:
    """Background loop: snapshot active workspaces, walk sizes, cache result."""
    while not listener.shutting_down.is_set():
        try:
            # Snapshot under lock (no I/O here)
            with listener.sessions_lock:
                ws_snapshot = [
                    {
                        "session_id": s.session_id,
                        "stream": s.stream,
                        "topic": s.topic,
                        "workspace": s.workspace,
                    }
                    for s in listener.active_sessions.values()
                    if s.process is not None
                ]

            # Expensive walk outside lock
            result = []
            for ws in ws_snapshot:
                try:
                    result.append({
                        "session_id": ws["session_id"],
                        "stream": ws["stream"],
                        "topic": ws["topic"],
                        "size_gb": _dir_size_gb(ws["workspace"]),
                    })
                except Exception:
                    logger.debug("Failed to size workspace %s", ws["session_id"], exc_info=True)

            with _workspace_sizes_lock:
                _workspace_sizes.clear()
                _workspace_sizes.extend(result)

            # Fixed dirs (sandbox user caches) — expensive walk, no lock held
            fixed = {}
            for p in _FIXED_DIRS:
                try:
                    fixed[p] = _dir_size_gb(p)
                except Exception:
                    logger.debug("Failed to size %s", p, exc_info=True)
            with _fixed_dir_sizes_lock:
                _fixed_dir_sizes.clear()
                _fixed_dir_sizes.update(fixed)
        except Exception:
            logger.debug("Workspace size collection failed", exc_info=True)

        listener.shutting_down.wait(timeout=_WORKSPACE_SIZES_INTERVAL)



# Caches shared across handler instances (module-level to survive per-request instantiation)
_stats_cache: dict = {}   # {"time": float, "data": dict}
_stats_cache_lock = threading.Lock()
_pca_cache: dict = {}     # {cache_key: {"count": N, "result": {...}, "computing": bool}}


def _pca_project(centered, n, dims, dot, norm):
    """Power-iteration PCA → 2D projection."""
    import random

    def mat_vec(data, v):
        projections = [dot(row, v) for row in data]
        result = [0.0] * len(v)
        for proj, row in zip(projections, data, strict=True):
            for j in range(len(v)):
                result[j] += proj * row[j]
        return result

    def power_iteration(data, n_iter=20):
        random.seed(42)
        v = [random.gauss(0, 1) for _ in range(len(data[0]))]
        n_v = norm(v)
        v = [x / n_v for x in v]
        for _ in range(n_iter):
            v_new = mat_vec(data, v)
            n_v = norm(v_new)
            v = [x / n_v for x in v_new]
        return v

    pc1 = power_iteration(centered)
    deflated = []
    for row in centered:
        proj = dot(row, pc1)
        deflated.append([row[j] - proj * pc1[j] for j in range(dims)])
    pc2 = power_iteration(deflated)
    del deflated

    return [(dot(row, pc1), dot(row, pc2)) for row in centered]


def _tsne_project(centered, n, dims, dot, norm):
    """t-SNE → 2D projection. Falls back to PCA if sklearn unavailable."""
    try:
        import numpy as np
        from sklearn.manifold import TSNE
        X = np.array(centered, dtype=np.float32)
        tsne = TSNE(n_components=2, perplexity=max(1, min(30, n // 4)), random_state=42,
                     init="pca", learning_rate="auto", n_iter=500)
        Y = tsne.fit_transform(X)
        return [(float(Y[i, 0]), float(Y[i, 1])) for i in range(n)]
    except ImportError:
        logger.info("sklearn not available for t-SNE, falling back to PCA")
        return _pca_project(centered, n, dims, dot, norm)


class _Handler(BaseHTTPRequestHandler):
    """Request handler with a reference to the listener."""

    # Set by start_http_server() via a class attribute on the dynamically
    # created subclass so each server gets its own listener reference.
    listener: ChatListener

    # Silence per-request log lines from BaseHTTPRequestHandler
    def log_message(self, format: str, *args: object) -> None:
        pass

    # ── Response helpers ──────────────────────────────────────────

    def _send_json(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_html(self, status: int, body: str) -> None:
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_binary(self, status: int, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ── Router ───────────────────────────────────────────────────

    def do_GET(self) -> None:
        path = self.path.split("?")[0].rstrip("/")  # strip query and trailing slash

        if path == "/health":
            self._handle_health()
        elif path == "/sessions":
            self._handle_sessions_list()
        elif path == "/scheduled":
            self._handle_scheduled_list()
        elif path == "/history":
            self._handle_history()
        elif path == "/stats/daily":
            self._handle_stats_daily()
        elif path.startswith("/history/") and path.endswith("/events"):
            self._handle_history_events(path)
        elif path.startswith("/history/by-session-id/"):
            self._handle_history_by_session_id(path)
        elif path == "/memory":
            self._handle_memory_list()
        elif path == "/memory/search":
            self._handle_memory_search()
        elif path == "/memory/topics":
            self._handle_memory_topics()
        elif path == "/memory/stats":
            self._handle_memory_stats()
        elif path == "/memory/embeddings":
            self._handle_memory_embeddings()
        elif path.startswith("/memory/entry/"):
            try:
                entry_id = int(path[len("/memory/entry/"):])
            except (ValueError, IndexError):
                self._send_json(400, {"error": "invalid entry id"})
                return
            self._handle_memory_entry(entry_id)
        elif path == "/chat/channels":
            self._handle_chat_channels()
        elif path == "/chat/users":
            self._handle_chat_users()
        elif path.startswith("/sessions/"):
            self._handle_session_detail(path)
        elif path.startswith("/static/"):
            self._handle_static(path)
        elif path == "/favicon.ico":
            self._send_binary(200, "image/x-icon", _get_favicon_bytes())
        elif path == "/maestro.png":
            self._send_binary(200, "image/png", _get_logo_bytes())
        elif path == "/dashboard":
            # Redirect /dashboard → / (keep query string for ?session=)
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            location = "/?" + qs if qs else "/"
            self.send_response(301)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
        elif path in ("", "/"):
            self._handle_dashboard()
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = self.path.split("?")[0].rstrip("/")
        if path == "/scheduled":
            self._handle_scheduled_create()
        else:
            self._send_json(404, {"error": "not found"})

    def do_DELETE(self) -> None:
        path = self.path.split("?")[0].rstrip("/")
        if path.startswith("/scheduled/"):
            job_id = path[len("/scheduled/"):]
            self._handle_scheduled_delete(job_id)
        elif path.startswith("/sessions/"):
            session_id = path[len("/sessions/"):]
            self._handle_session_terminate(session_id)
        else:
            self._send_json(404, {"error": "not found"})

    def do_PUT(self) -> None:
        path = self.path.split("?")[0].rstrip("/")
        if path.startswith("/scheduled/"):
            job_id = path[len("/scheduled/"):]
            self._handle_scheduled_update(job_id)
        else:
            self._send_json(404, {"error": "not found"})

    # ── GET /health ──────────────────────────────────────────────

    def _handle_health(self) -> None:
        listener = self.listener

        with listener.sessions_lock:
            active = listener._active_count_locked()
            queued = len(listener.queue)

        # Scheduled task count (best-effort, scheduler may not be running)
        scheduled_tasks = 0
        if listener.scheduler and _scheduler_running(listener.scheduler):
            try:
                scheduled_tasks = len(listener.scheduler.get_jobs())
            except Exception:
                pass

        uptime = time.time() - listener.started_at

        # Total session count from persistent DB
        try:
            total_sessions = get_session_count(listener.session_history_db)
        except Exception:
            total_sessions = 0

        # Disk stats (single statvfs syscall — microseconds)
        try:
            du = shutil.disk_usage(listener.config.workspaces_path)
            disk = {
                "total_gb": round(du.total / (1024 ** 3), 1),
                "free_gb": round(du.free / (1024 ** 3), 1),
            }
        except Exception:
            disk = {"total_gb": None, "free_gb": None}

        # Per-workspace sizes from background collector
        with _workspace_sizes_lock:
            ws_list = list(_workspace_sizes)
        disk["workspaces"] = ws_list
        disk["used_gb"] = round(sum(w["size_gb"] for w in ws_list), 2)

        with _fixed_dir_sizes_lock:
            system_gb = dict(_fixed_dir_sizes)
        disk["system_gb"] = system_gb

        # Memory stats (single syscall — .available includes reclaimable cache on Linux)
        try:
            vm = psutil.virtual_memory()
            memory = {
                "total_gb": round(vm.total / (1024 ** 3), 1),
                "available_gb": round(vm.available / (1024 ** 3), 1),
            }
        except Exception:
            memory = {"total_gb": None, "available_gb": None}

        self._send_json(200, {
            "status": "ok",
            "uptime": round(uptime, 1),
            "sessions": {
                "active": active,
                "queued": queued,
                "scheduled": scheduled_tasks,
                "total": total_sessions,
            },
            "disk": disk,
            "memory": memory,
        })

    # ── Shared data builder ──────────────────────────────────────

    def _get_sessions_data(self) -> dict[str, Any]:
        """Build sessions + queue snapshot with live log stats.

        Acquires sessions_lock briefly for the snapshot, then releases
        it before doing any file I/O (log parsing).
        """
        listener = self.listener
        now = time.time()

        # Snapshot under lock
        with listener.sessions_lock:
            sessions_snapshot = list(listener.active_sessions.values())
            queue_snapshot = list(listener.queue)

        started_at = listener.started_at

        active_log_paths: set[str] = set()
        active_list: list[dict[str, Any]] = []

        for s in sessions_snapshot:
            pid = s.process.pid if s.process else None
            alive = s.process is not None and s.process.poll() is None

            entry: dict[str, Any] = {
                "stream": s.stream,
                "topic": s.topic,
                "session_id": s.session_id,
                "claude_session_id": s.claude_session_id,
                "started_at": s.started_at,
                "elapsed_seconds": round(now - s.started_at, 1),
                "pid": pid,
                "alive": alive,
                "last_activity": 0.0,
                "is_listening": False,
                "last_thinking": "",
                "user_email": s.user_email,
                "trigger_message_id": s.trigger_message_id,
                "trigger_type": s.trigger_type,
                "trigger_ref": s.trigger_ref,
            }

            if s.log_file and s.log_file.exists():
                log_path = str(s.log_file)
                active_log_paths.add(log_path)
                log_state = parse_log_incremental(log_path)
                entry.update(session_stats(log_state, is_live=True))
                entry["last_activity"] = log_state.last_activity_ts
                entry["is_listening"] = log_state.is_listening
                entry["last_thinking"] = log_state.last_thinking
            else:
                entry.update(session_stats(SessionLogState(), is_live=True))

            active_list.append(entry)

        # Evict stale cache entries
        evict_stale_cache(active_log_paths)

        queued_list = [
            {
                "stream": q.stream,
                "topic": q.topic,
                "user_email": q.user_email,
                "queued_at": q.queued_at,
                "waiting_seconds": round(now - q.queued_at, 1),
            }
            for q in queue_snapshot
        ]

        # Base URL of the chat platform, when the adapter exposes one (used by
        # the dashboard to build deep links). The local backend has none.
        chat_site = getattr(listener.client, "base_url", "") or ""

        return {
            "active_sessions": active_list,
            "queued_requests": queued_list,
            "uptime": round(now - started_at, 1),
            "chat_site": chat_site,
        }

    # ── GET /sessions ────────────────────────────────────────────

    def _handle_sessions_list(self) -> None:
        self._send_json(200, self._get_sessions_data())

    # ── GET /sessions/{stream}/{topic} ───────────────────────────

    def _handle_session_detail(self, path: str) -> None:
        parts = path.split("/")  # ['', 'sessions', ...]

        # ?kill — terminate via GET (admin convenience for browser/curl)
        # Must be checked before the len guard since /sessions/{session_id}?kill has only 3 parts.
        qs = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        if "kill" in qs:
            session_id = unquote(parts[2]) if len(parts) >= 3 else ""
            if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{8,12}", session_id):
                self._handle_session_terminate(session_id)
            else:
                self._send_json(400, {"error": "expected /sessions/{session_id}?kill"})
            return

        # Detail view requires /sessions/{stream}/{topic}
        if len(parts) < 4:
            self._send_json(400, {"error": "expected /sessions/{stream}/{topic}"})
            return

        stream = unquote(parts[2])
        topic = unquote("/".join(parts[3:]))  # topic may contain slashes

        listener = self.listener
        key = (stream.lower(), topic.lower())

        with listener.sessions_lock:
            session = listener.active_sessions.get(key)

        if session is None:
            self._send_json(404, {"error": "session not found"})
            return

        now = time.time()
        pid = session.process.pid if session.process else None
        alive = session.process is not None and session.process.poll() is None

        result: dict[str, Any] = {
            "stream": session.stream,
            "topic": session.topic,
            "session_id": session.session_id,
            "claude_session_id": session.claude_session_id,
            "started_at": session.started_at,
            "elapsed_seconds": round(now - session.started_at, 1),
            "pid": pid,
            "alive": alive,
            "tool_chain": [],
            "last_activity": 0.0,
            "recent_events": [],
            "result_data": {},
            "trigger_message_id": session.trigger_message_id,
            "trigger_type": session.trigger_type,
            "trigger_ref": session.trigger_ref,
        }

        if session.log_file and session.log_file.exists():
            log_state = parse_log_incremental(str(session.log_file))
            result.update(session_stats(log_state, is_live=True))
            result["tool_chain"] = log_state.tool_chain
            result["last_activity"] = log_state.last_activity_ts
            result["is_listening"] = log_state.is_listening
            result["last_thinking"] = log_state.last_thinking
            result["recent_events"] = list(log_state.recent_events)
            result["result_data"] = log_state.result_data
        else:
            result.update(session_stats(SessionLogState(), is_live=True))

        self._send_json(200, result)

    # ── GET /history ──────────────────────────────────────────────

    def _handle_history(self) -> None:
        listener = self.listener
        # Parse ?offset=N for pagination
        qs = parse_qs(urlparse(self.path).query)
        try:
            offset = max(0, int(qs.get("offset", ["0"])[0]))
        except (ValueError, TypeError):
            offset = 0
        limit = 10
        try:
            sessions = get_recent_sessions(listener.session_history_db, limit=limit, offset=offset)
            total = get_session_count(listener.session_history_db)
        except Exception:
            sessions = []
            total = 0
        self._send_json(200, {"sessions": sessions, "total": total})

    # ── GET /stats/daily ────────────────────────────────────────

    def _handle_stats_daily(self) -> None:
        """Return per-day/week/month session counts.

        Query params:
            range: '30d' | '90d' | '1y' | 'all' (preset, default '30d')
            start: YYYY-MM-DD (overrides range)
            end:   YYYY-MM-DD (default today)
            bucket: 'auto' | 'day' | 'week' | 'month' (default 'auto')
        """
        listener = self.listener
        qs = parse_qs(urlparse(self.path).query)
        range_preset = (qs.get("range") or ["30d"])[0]
        start = (qs.get("start") or [None])[0]
        end = (qs.get("end") or [None])[0]
        bucket = (qs.get("bucket") or ["auto"])[0]
        if bucket not in VALID_BUCKETS:
            bucket = "auto"

        # Resolve preset → start_date
        if not start:
            preset_days = _STATS_RANGE_PRESETS.get(range_preset, 30)
            if preset_days is None:
                start = "all"
            else:
                today = datetime.now(ZoneInfo("America/Los_Angeles"))
                start = (today - timedelta(days=preset_days)).strftime("%Y-%m-%d")

        try:
            stats = get_session_stats(
                listener.session_history_db,
                start_date=start,
                end_date=end,
                bucket=bucket,
            )
        except Exception:
            stats = {
                "total_sessions": 0, "total_clean": 0, "total_failed": 0,
                "range_total": 0, "range_clean": 0, "range_failed": 0,
                "bucket": "day", "start_date": "", "end_date": "",
                "daily": [],
            }
        self._send_json(200, stats)

    # ── GET /history/by-session-id/{sid} ────────────────────────

    def _handle_history_by_session_id(self, path: str) -> None:
        """Look up a completed session by its session_id (UUID4 or legacy hex)."""
        parts = path.split("/")  # ['', 'history', 'by-session-id', sid]
        sid = parts[3] if len(parts) > 3 else ""
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{8,12}", sid):
            self._send_json(400, {"error": "invalid session_id format"})
            return
        listener = self.listener
        try:
            session = get_session_by_session_id(listener.session_history_db, sid)
        except Exception:
            session = None
        if session is None:
            self._send_json(404, {"error": "session not found"})
            return
        self._send_json(200, session)

    # ── GET /history/{id}/events ─────────────────────────────────

    def _handle_history_events(self, path: str) -> None:
        """Parse the log file for a historic session and return its events."""
        parts = path.split("/")  # ['', 'history', id, 'events']
        try:
            session_id = int(parts[2])
        except (IndexError, ValueError):
            self._send_json(400, {"error": "bad id"})
            return

        listener = self.listener
        try:
            session = get_session_by_id(listener.session_history_db, session_id)
        except Exception:
            session = None

        if session is None:
            self._send_json(404, {"error": "session not found"})
            return

        log_path = session.get("log_file", "")

        # Fallback when log file is missing — return DB values in canonical shape
        if not log_path or not os.path.isfile(log_path):
            db_cost = session.get("total_cost_usd")
            self._send_json(200, {
                "events": [], "turns": 0, "tool_count": 0, "tool_errors": 0,
                "model": "", "tool_chain": [], "result_data": {},
                "input_tokens": session.get("input_tokens", 0),
                "output_tokens": session.get("output_tokens", 0),
                "cache_read_tokens": 0, "cache_creation_tokens": 0,
                "peak_context": 0,
                "last_turn_context": 0, "context_limit": 0,
                "cost_usd": db_cost, "cost_is_estimate": db_cost is None,
            })
            return

        log_state = parse_log_full(log_path)
        stats = session_stats(log_state, is_live=False)
        stats["events"] = list(log_state.recent_events)
        stats["tool_chain"] = log_state.tool_chain
        stats["result_data"] = log_state.result_data  # for timeline summary footer
        self._send_json(200, stats)

    # ── GET /chat/channels ─────────────────────────────────────

    def _handle_chat_channels(self) -> None:
        cached = _get_cached_chat("streams")
        if cached is not None:
            self._send_json(200, cached)
            return

        listener = self.listener
        try:
            channels = listener.client.channels()
            streams_out = []
            for ch in channels:
                sid = ch.id
                name = ch.name
                topics = []
                if sid:
                    try:
                        topics = listener.client.threads(sid)
                    except Exception:
                        pass
                streams_out.append({"name": name, "stream_id": sid, "topics": topics})
            _set_cached_chat("streams", streams_out)
            self._send_json(200, streams_out)
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    # ── GET /chat/users ──────────────────────────────────────

    def _handle_chat_users(self) -> None:
        cached = _get_cached_chat("users")
        if cached is not None:
            self._send_json(200, cached)
            return

        listener = self.listener
        try:
            users = listener.client.users()
            bot_user_id = getattr(listener.client, "bot_user_id", None)
            users_out = [
                {"full_name": u.name, "email": u.email}
                for u in users
                if u.id != bot_user_id
            ]
            _set_cached_chat("users", users_out)
            self._send_json(200, users_out)
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    # ── GET /memory ───────────────────────────────────────────

    def _handle_memory_list(self) -> None:
        """GET /memory — list recent memory entries."""
        qs = parse_qs(urlparse(self.path).query)
        try:
            limit = min(int(qs.get("limit", ["50"])[0]), 200)
        except (ValueError, TypeError):
            limit = 50
        try:
            offset = max(0, int(qs.get("offset", ["0"])[0]))
        except (ValueError, TypeError):
            offset = 0
        user_filter = qs.get("user", [""])[0]

        from lib.memory import _ensure_entries_table, _get_db_conn

        listener = self.listener
        try:
            conn = _get_db_conn(listener.config.memory_path)
            try:
                _ensure_entries_table(conn)

                include_stale = qs.get("include_stale", ["0"])[0] == "1"
                stale_clause = "" if include_stale else "AND stale = 0"

                if user_filter:
                    rows = conn.execute(
                        f"""SELECT id, source, block_text, tags, stream, topic,
                                  user_email, created_at, last_used, use_count,
                                  stale, valid_from, valid_until,
                                  importance, category, entities
                           FROM memory_entries
                           WHERE user_email = ? {stale_clause}
                           ORDER BY created_at DESC
                           LIMIT ? OFFSET ?""",
                        (user_filter, limit, offset),
                    ).fetchall()
                    total = conn.execute(
                        f"SELECT COUNT(*) FROM memory_entries WHERE user_email = ? {stale_clause}",
                        (user_filter,),
                    ).fetchone()[0]
                else:
                    rows = conn.execute(
                        f"""SELECT id, source, block_text, tags, stream, topic,
                                  user_email, created_at, last_used, use_count,
                                  stale, valid_from, valid_until,
                                  importance, category, entities
                           FROM memory_entries
                           WHERE 1=1 {stale_clause}
                           ORDER BY created_at DESC
                           LIMIT ? OFFSET ?""",
                        (limit, offset),
                    ).fetchall()
                    total = conn.execute(
                        f"SELECT COUNT(*) FROM memory_entries WHERE 1=1 {stale_clause}",
                    ).fetchone()[0]

                from datetime import datetime

                from lib.memory import _get_facts_for_entries

                entry_ids = [r[0] for r in rows]
                facts_map = _get_facts_for_entries(conn, entry_ids)

                entries = []
                for r in rows:
                    eid = r[0]
                    created_iso = (
                        datetime.fromtimestamp(r[7], tz=UTC).isoformat()
                        if r[7] else None
                    )
                    last_used_iso = (
                        datetime.fromtimestamp(r[8], tz=UTC).isoformat()
                        if r[8] else None
                    )
                    entry_facts = facts_map.get(eid, [])
                    entries.append({
                        "id": eid,
                        "source": r[1],
                        "block_text": r[2],
                        "tags": r[3],
                        "stream": r[4],
                        "topic": r[5],
                        "user_email": r[6],
                        "created_at": created_iso,
                        "last_used": last_used_iso,
                        "use_count": r[9],
                        "stale": bool(r[10]),
                        "valid_from": r[11],
                        "valid_until": r[12],
                        "facts": entry_facts,
                        "importance": r[13],
                        "category": r[14],
                        "entities": r[15],
                    })

                self._send_json(200, {"entries": entries, "total": total})
            finally:
                conn.close()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    # ── GET /memory/search ───────────────────────────────────

    def _handle_memory_search(self) -> None:
        """GET /memory/search — hybrid search."""
        qs = parse_qs(urlparse(self.path).query)
        query = qs.get("q", [""])[0]
        try:
            limit = min(int(qs.get("limit", ["10"])[0]), 50)
        except (ValueError, TypeError):
            limit = 10

        if not query:
            self._send_json(400, {"error": "q parameter is required"})
            return

        from lib.memory import _hybrid_search

        listener = self.listener
        try:
            results = _hybrid_search(
                listener.config.memory_path, query, limit=limit,
            )
            self._send_json(200, {
                "results": [
                    {"id": eid, "source": source, "block_text": text, "score": round(score, 4)}
                    for eid, source, text, score in results
                ],
            })
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    # ── GET /memory/topics ───────────────────────────────────

    def _handle_memory_topics(self) -> None:
        """GET /memory/topics — list memory sources with entry counts."""
        from lib.memory import _ensure_entries_table, _get_db_conn

        listener = self.listener
        base = listener.config.memory_path

        try:
            conn = _get_db_conn(base)
            try:
                _ensure_entries_table(conn)
                rows = conn.execute(
                    """SELECT source, COUNT(*) as cnt
                       FROM memory_entries
                       WHERE stale = 0
                       GROUP BY source
                       ORDER BY cnt DESC"""
                ).fetchall()
                topics = [
                    {"name": source, "entry_count": cnt}
                    for source, cnt in rows
                ]
            finally:
                conn.close()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return

        self._send_json(200, {"topics": topics})

    # ── GET /memory/entry/{id} ───────────────────────────────

    def _handle_memory_entry(self, entry_id: int) -> None:
        """GET /memory/entry/{id} — single entry detail."""
        from lib.memory import _ensure_entries_table, _get_db_conn, _get_facts_for_entry

        listener = self.listener
        try:
            conn = _get_db_conn(listener.config.memory_path)
            try:
                _ensure_entries_table(conn)
                row = conn.execute(
                    """SELECT id, source, block_text, tags, stream, topic,
                              user_email, created_at, last_used, use_count,
                              stale, valid_from, valid_until,
                              importance, category, entities
                       FROM memory_entries WHERE id = ?""",
                    (entry_id,),
                ).fetchone()
                entry_facts = _get_facts_for_entry(conn, entry_id) if row else []
            finally:
                conn.close()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return

        if row is None:
            self._send_json(404, {"error": "entry not found"})
            return

        from datetime import datetime

        created_iso = (
            datetime.fromtimestamp(row[7], tz=UTC).isoformat()
            if row[7] else None
        )
        last_used_iso = (
            datetime.fromtimestamp(row[8], tz=UTC).isoformat()
            if row[8] else None
        )

        self._send_json(200, {
            "id": row[0],
            "source": row[1],
            "block_text": row[2],
            "tags": row[3],
            "stream": row[4],
            "topic": row[5],
            "user_email": row[6],
            "created_at": created_iso,
            "last_used": last_used_iso,
            "use_count": row[9],
            "stale": bool(row[10]),
            "valid_from": row[11],
            "valid_until": row[12],
            "facts": entry_facts,
            "importance": row[13],
            "category": row[14],
            "entities": row[15],
        })

    # ── GET /memory/stats ─────────────────────────────────────

    def _handle_memory_stats(self) -> None:
        """GET /memory/stats — aggregate stats for visualizations.

        Cached for 30 seconds to avoid recomputing SQL aggregations
        on every dashboard poll.
        """
        from lib.memory import _ensure_entries_table, _get_db_conn, _get_fts_db

        now = time.time()
        with _stats_cache_lock:
            if _stats_cache.get("data") and now - _stats_cache.get("time", 0) < 30:
                self._send_json(200, _stats_cache["data"])
                return

        listener = self.listener
        try:
            conn = _get_db_conn(listener.config.memory_path)
            try:
                _ensure_entries_table(conn)

                # 2. Stream distribution
                stream_dist = conn.execute(
                    """SELECT stream, COUNT(*) as cnt
                       FROM memory_entries
                       WHERE stream <> '' AND stale = 0
                       GROUP BY stream ORDER BY cnt DESC"""
                ).fetchall()

                # 4. Tag frequency (individual tags, split from tag strings)
                tag_rows = conn.execute(
                    "SELECT tags FROM memory_entries WHERE tags <> '' AND stale = 0"
                ).fetchall()
                tag_counts: dict[str, int] = {}
                for (tags_str,) in tag_rows:
                    for m in re.finditer(r"#([\w-]+)", tags_str):
                        tag = m.group(1).lower()
                        tag_counts[tag] = tag_counts.get(tag, 0) + 1
                # Sort by count desc
                sorted_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)

                # 5. Tag co-occurrence (build edge list)
                top_tag_set = {t for t, _ in sorted_tags[:30]}
                cooccurrence: dict[str, int] = {}
                for (tags_str,) in tag_rows:
                    entry_tags = [m.group(1).lower() for m in re.finditer(r"#([\w-]+)", tags_str)]
                    top_in_entry = [t for t in entry_tags if t in top_tag_set]
                    for i in range(len(top_in_entry)):
                        for j in range(i + 1, len(top_in_entry)):
                            a, b = sorted([top_in_entry[i], top_in_entry[j]])
                            key = f"{a}|{b}"
                            cooccurrence[key] = cooccurrence.get(key, 0) + 1
                # Filter to edges with weight >= 3
                edges = [
                    {"source": k.split("|")[0], "target": k.split("|")[1], "weight": v}
                    for k, v in cooccurrence.items() if v >= 3
                ]

                # 19. Fact predicate distribution — query memory_facts directly
                from lib.memory import _ensure_facts_backfill, _ensure_facts_table
                _ensure_facts_table(conn)
                _ensure_facts_backfill(conn)
                fact_rows = conn.execute(
                    "SELECT subject, predicate, object FROM memory_facts "
                    "WHERE valid_until IS NULL"
                ).fetchall()
                fact_nodes: dict[str, int] = {}
                fact_edges_list: list[dict] = []
                for s_raw, p_raw, o_raw in fact_rows:
                    p = normalize_predicate(p_raw)
                    s_name = s_raw.lower()
                    o_name = o_raw.lower()
                    if s_name:
                        fact_nodes[s_name] = fact_nodes.get(s_name, 0) + 1
                    if o_name:
                        fact_nodes[o_name] = fact_nodes.get(o_name, 0) + 1
                    if s_name and o_name:
                        fact_edges_list.append({
                            "source": s_name, "target": o_name,
                            "predicate": p,
                        })
                # All fact nodes by degree; mark top-quartile as hubs
                top_fact_nodes = sorted(fact_nodes.items(), key=lambda x: x[1], reverse=True)
                hub_cutoff = max(1, len(top_fact_nodes) // 4)
                top_fact_set = {n for n, _ in top_fact_nodes[:hub_cutoff]}
                # Aggregate parallel edges between same pair
                edge_agg: dict[str, dict] = {}
                for e in fact_edges_list:
                    if e["source"] not in top_fact_set and e["target"] not in top_fact_set:
                        continue
                    key = f"{e['source']}|||{e['target']}"
                    if key not in edge_agg:
                        edge_agg[key] = {"source": e["source"], "target": e["target"],
                                         "predicates": [], "weight": 0}
                    edge_agg[key]["weight"] += 1
                    if len(edge_agg[key]["predicates"]) < 3:
                        edge_agg[key]["predicates"].append(e["predicate"])
                # Sort edges by weight (strongest first)
                sorted_edges = sorted(edge_agg.values(), key=lambda e: -e["weight"])
                # Only include nodes actually referenced by kept edges
                referenced_nodes: set[str] = set()
                for e in sorted_edges:
                    referenced_nodes.add(e["source"])
                    referenced_nodes.add(e["target"])
                fact_edges_filtered = [
                    {"source": e["source"], "target": e["target"],
                     "predicate": ", ".join(e["predicates"][:2]), "weight": e["weight"]}
                    for e in sorted_edges
                ]
                # Build node list: only nodes that appear in edges
                all_fact_nodes = [(n, fact_nodes.get(n, 1)) for n in referenced_nodes]

                # 23. Totals
                facts_entry_count = conn.execute(
                    "SELECT COUNT(DISTINCT entry_id) FROM memory_facts "
                    "WHERE valid_until IS NULL"
                ).fetchone()[0]
                totals = conn.execute(
                    "SELECT COUNT(*) FROM memory_entries WHERE stale = 0"
                ).fetchone()

                # 23b. Category breakdown and DB size
                cat_rows = conn.execute(
                    """SELECT category, COUNT(*) FROM memory_entries
                       WHERE category <> '' AND stale = 0 GROUP BY category"""
                ).fetchall()
                categories = {c: n for c, n in cat_rows}

                db_file = str(_get_fts_db(listener.config.memory_path))
                try:
                    db_size_bytes = os.path.getsize(db_file)
                except OSError:
                    db_size_bytes = 0

                # 27. Entity co-occurrence (top 50 entities, edge list)
                entity_rows = conn.execute(
                    "SELECT entities FROM memory_entries WHERE entities <> '' AND stale = 0"
                ).fetchall()
                entity_counts: dict[str, int] = {}
                for (ent_str,) in entity_rows:
                    for ent in [e for e in ent_str.split("|") if e]:
                        if len(ent) > 1:
                            ent = ent.lower()
                            entity_counts[ent] = entity_counts.get(ent, 0) + 1
                top_entities = sorted(entity_counts.items(), key=lambda x: x[1], reverse=True)
                top_entity_set = {e for e, _ in top_entities[:50]}
                entity_cooccurrence: dict[str, int] = {}
                for (ent_str,) in entity_rows:
                    ents = [e.lower() for e in ent_str.split("|") if e and e.lower() in top_entity_set]
                    for i in range(len(ents)):
                        for j in range(i + 1, len(ents)):
                            a, b = sorted([ents[i], ents[j]])
                            key = f"{a}|{b}"
                            entity_cooccurrence[key] = entity_cooccurrence.get(key, 0) + 1
                entity_edges = [
                    {"source": k.split("|")[0], "target": k.split("|")[1], "weight": v}
                    for k, v in entity_cooccurrence.items() if v >= 2
                ]

                # 27b. Tag ↔ Entity cross-edges (same entry co-occurrence)
                tag_entity_rows = conn.execute(
                    """SELECT tags, entities FROM memory_entries
                       WHERE tags <> '' AND entities <> '' AND entities IS NOT NULL
                             AND stale = 0"""
                ).fetchall()
                te_cooccurrence: dict[str, int] = {}
                for te_tags_str, te_ent_str in tag_entity_rows:
                    te_tags = [m.group(1).lower() for m in re.finditer(r"#([\w-]+)", te_tags_str)
                               if m.group(1).lower() in top_tag_set]
                    te_ents = [e.lower() for e in te_ent_str.split("|")
                               if e and len(e) > 1 and e.lower() in top_entity_set]
                    for tag in te_tags:
                        for ent in te_ents:
                            key = f"t:{tag}|e:{ent}"
                            te_cooccurrence[key] = te_cooccurrence.get(key, 0) + 1
                tag_entity_edges = [
                    {"source": k.split("|")[0], "target": k.split("|")[1], "weight": v}
                    for k, v in te_cooccurrence.items() if v >= 2
                ]

                # 28. Stream × Entity co-occurrence
                stream_entity_rows = conn.execute(
                    """SELECT stream, entities FROM memory_entries
                       WHERE stream <> '' AND entities <> '' AND entities IS NOT NULL
                             AND stale = 0"""
                ).fetchall()
                # Count entity frequency per stream
                stream_ent_freq: dict[str, dict[str, int]] = {}
                global_ent_freq: dict[str, int] = {}
                for st, ent_str in stream_entity_rows:
                    for ent in [e for e in ent_str.split("|") if e]:
                        if len(ent) > 1:
                            ent = ent.lower()
                            stream_ent_freq.setdefault(st, {}).setdefault(ent, 0)
                            stream_ent_freq[st][ent] += 1
                            global_ent_freq[ent] = global_ent_freq.get(ent, 0) + 1
                # All entities globally, then build stream×entity edges
                top30_ents = sorted(global_ent_freq.items(), key=lambda x: -x[1])
                top30_set = {e for e, _ in top30_ents}
                # Edges: entity appears in multiple streams
                ent_streams: dict[str, list[str]] = {}
                for st, ents in stream_ent_freq.items():
                    for ent in ents:
                        if ent in top30_set:
                            ent_streams.setdefault(ent, []).append(st)
                se_edges = []
                for ent, sts in ent_streams.items():
                    unique_sts = list(set(sts))
                    for i in range(len(unique_sts)):
                        for j in range(i + 1, len(unique_sts)):
                            a, b = sorted([unique_sts[i], unique_sts[j]])
                            se_edges.append({"source": a, "target": b, "entity": ent,
                                             "weight": min(stream_ent_freq.get(a, {}).get(ent, 0),
                                                           stream_ent_freq.get(b, {}).get(ent, 0))})

                result = {
                    "totals": {
                        "total": totals[0],
                        "with_facts": facts_entry_count,
                        "categories": categories,
                        "db_size_bytes": db_size_bytes,
                    },
                    "stream_dist": [{"stream": s, "count": c} for s, c in stream_dist],
                    "fact_nodes": [{"name": n, "degree": d, "hub": n in top_fact_set} for n, d in all_fact_nodes],
                    "fact_edges": fact_edges_filtered,
                    "tag_freq": [{"tag": t, "count": c} for t, c in sorted_tags],
                    "tag_edges": edges,
                    "entity_freq": [{"entity": e, "count": c} for e, c in top_entities],
                    "entity_edges": entity_edges,
                    "tag_entity_edges": tag_entity_edges,
                    "stream_entity_edges": se_edges,
                }
                with _stats_cache_lock:
                    _stats_cache["data"] = result
                    _stats_cache["time"] = now
                self._send_json(200, result)
            finally:
                conn.close()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    # ── GET /memory/embeddings ─────────────────────────────────

    def _handle_memory_embeddings(self) -> None:
        """GET /memory/embeddings?method=pca|tsne — 2D projection of embedded entries.

        Supports query params:
          method: pca (default), tsne
          dims: truncate embeddings to N dims before projection (default 256,
                leverages Matryoshka property of text-embedding-3-large)

        Computation runs in a background thread; returns cached result or
        a "computing" status while the first computation completes.
        """
        import struct
        from datetime import datetime

        from lib.memory import _ensure_entries_table, _get_db_conn

        qs = parse_qs(urlparse(self.path).query)
        method = qs.get("method", ["pca"])[0]
        if method not in ("pca", "tsne"):
            method = "pca"
        trunc_dims = int(qs.get("dims", ["256"])[0])
        trunc_dims = max(16, min(3072, trunc_dims))

        cache_key = f"{method}_{trunc_dims}"
        cache = _pca_cache
        listener = self.listener

        # Count current embeddings
        try:
            conn = _get_db_conn(listener.config.memory_path)
            try:
                _ensure_entries_table(conn)
                count = conn.execute(
                    "SELECT COUNT(*) FROM memory_entries WHERE embedding IS NOT NULL AND stale = 0"
                ).fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return

        if count < 3:
            self._send_json(200, {"points": [], "error": "need >= 3 embedded entries"})
            return

        # Per-method cache (TTL floor prevents recompute storms during dreaming)
        method_cache = cache.get(cache_key, {})
        if method_cache.get("result"):
            age = time.time() - method_cache.get("computed_at", 0)
            if age < 300 or method_cache.get("count") == count:
                self._send_json(200, method_cache["result"])
                return

        if method_cache.get("computing"):
            self._send_json(200, {"points": [], "status": f"computing {method}...", "count": count})
            return

        # Launch background computation
        if cache_key not in cache:
            cache[cache_key] = {}
        cache[cache_key]["computing"] = True
        mem_path = listener.config.memory_path

        def compute():
            import math
            import random
            try:
                conn2 = _get_db_conn(mem_path)
                try:
                    _ensure_entries_table(conn2)
                    rows = conn2.execute(
                        """SELECT id, stream, tags, embedding, created_at,
                                  LENGTH(block_text) as text_len,
                                  substr(block_text, 1, 120) as preview,
                                  source, use_count,
                                  category, importance, entities
                           FROM memory_entries
                           WHERE embedding IS NOT NULL AND stale = 0
                           ORDER BY created_at"""
                    ).fetchall()
                    from lib.memory import _get_facts_for_entries as _gffe
                    brain_facts_map = _gffe(conn2, [r[0] for r in rows])
                finally:
                    conn2.close()

                n = len(rows)
                full_dims = len(rows[0][3]) // 4

                # Unpack and truncate to Matryoshka subset
                use_dims = min(trunc_dims, full_dims)
                vecs = [list(struct.unpack(f"{full_dims}f", r[3]))[:use_dims] for r in rows]

                # Center
                mean = [0.0] * use_dims
                for v in vecs:
                    for j in range(use_dims):
                        mean[j] += v[j]
                for j in range(use_dims):
                    mean[j] /= n
                centered = [[v[j] - mean[j] for j in range(use_dims)] for v in vecs]
                del vecs

                def dot(a, b):
                    return sum(x * y for x, y in zip(a, b, strict=True))

                def norm(a):
                    return math.sqrt(dot(a, a)) or 1e-10

                # ── Projection method ──
                if method == "tsne":
                    projections_2d = _tsne_project(centered, n, use_dims, dot, norm)
                else:  # pca
                    projections_2d = _pca_project(centered, n, use_dims, dot, norm)

                # K-means clustering on 2D projections
                k = min(8, max(3, n // 50))
                random.seed(42)
                centroids = [projections_2d[random.randint(0, n - 1)]]
                for _ in range(k - 1):
                    dists = []
                    for px2, py2 in projections_2d:
                        min_d = min((px2 - cx2) ** 2 + (py2 - cy2) ** 2 for cx2, cy2 in centroids)
                        dists.append(min_d)
                    total_d = sum(dists)
                    if total_d == 0:
                        centroids.append(projections_2d[random.randint(0, n - 1)])
                        continue
                    r_val = random.random() * total_d
                    cumsum = 0
                    for idx, d in enumerate(dists):
                        cumsum += d
                        if cumsum >= r_val:
                            centroids.append(projections_2d[idx])
                            break

                assignments = [0] * n
                for _ in range(20):
                    for i, (px2, py2) in enumerate(projections_2d):
                        best_c, best_d = 0, float('inf')
                        for ci, (cx2, cy2) in enumerate(centroids):
                            d = (px2 - cx2) ** 2 + (py2 - cy2) ** 2
                            if d < best_d:
                                best_d, best_c = d, ci
                        assignments[i] = best_c
                    new_centroids = [(0, 0)] * k
                    counts_c = [0] * k
                    for i, (px2, py2) in enumerate(projections_2d):
                        c = assignments[i]
                        new_centroids[c] = (new_centroids[c][0] + px2, new_centroids[c][1] + py2)
                        counts_c[c] += 1
                    centroids = [
                        (nx / max(1, cnt), ny / max(1, cnt))
                        for (nx, ny), cnt in zip(new_centroids, counts_c, strict=True)
                    ]

                points = []
                for i, r in enumerate(rows):
                    eid = r[0]
                    entry_tags = [t.lower() for t in re.findall(r"#([\w-]+)", r[2] or "")]
                    created_iso = (
                        datetime.fromtimestamp(r[4], tz=UTC).isoformat()
                        if r[4] else None
                    )
                    points.append({
                        "id": eid, "x": round(projections_2d[i][0], 4),
                        "y": round(projections_2d[i][1], 4),
                        "stream": r[1] or "", "tags": entry_tags[:5],
                        "created_at": created_iso, "text_len": r[5],
                        "preview": r[6], "source": r[7], "use_count": r[8],
                        "cluster": assignments[i],
                        "category": r[9] or "", "importance": r[10] or 0,
                        "entities": [e.lower() for e in (r[11] or "").split("|") if e][:5],
                        "facts": _parse_facts_compact(brain_facts_map.get(eid, [])),
                    })

                cache[cache_key]["result"] = {
                    "points": points,
                    "count": len(points),
                    "centroids": [{"x": round(cx2, 4), "y": round(cy2, 4)} for cx2, cy2 in centroids],
                    "k": k,
                    "method": method,
                    "dims": use_dims,
                }
                cache[cache_key]["count"] = n
                cache[cache_key]["computed_at"] = time.time()
            except Exception:
                logger.debug("%s computation failed", method, exc_info=True)
            finally:
                cache[cache_key]["computing"] = False

        threading.Thread(target=compute, daemon=True, name=f"{method}-compute").start()
        self._send_json(200, {"points": [], "status": f"computing {method}...", "count": count})

    # ── GET /scheduled ─────────────────────────────────────────

    def _handle_scheduled_list(self) -> None:
        listener = self.listener
        scheduler = listener.scheduler
        if not scheduler:
            self._send_json(200, [])
            return
        if not _scheduler_running(scheduler):
            self._send_json(503, {"error": "scheduler starting"})
            return
        try:
            tasks = list_tasks(scheduler)
        except Exception:
            tasks = []
        self._send_json(200, tasks)

    # ── POST /scheduled ────────────────────────────────────────

    def _handle_scheduled_create(self) -> None:
        listener = self.listener
        scheduler = listener.scheduler
        if not scheduler:
            self._send_json(500, {"error": "scheduler not available"})
            return
        if not _scheduler_running(scheduler):
            self._send_json(503, {"error": "scheduler starting"})
            return

        try:
            content_len = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(content_len)) if content_len else {}
        except (json.JSONDecodeError, ValueError):
            self._send_json(400, {"error": "invalid JSON body"})
            return

        task_kind = body.get("type", "cron").strip()  # "cron" or "oneshot"
        prompt = body.get("prompt", "").strip()
        display_name = body.get("display_name", "").strip()
        target_type = body.get("target_type", "stream").strip()
        target_stream = body.get("target_stream", "").strip()
        target_topic = body.get("target_topic", "").strip()
        target_email = body.get("target_email", "").strip()
        mention_email = body.get("mention_email", "").strip()

        if not prompt:
            self._send_json(400, {"error": "prompt is required"})
            return

        if not display_name:
            self._send_json(400, {"error": "display_name is required"})
            return

        if target_type not in ("stream", "dm"):
            self._send_json(400, {"error": "target_type must be 'stream' or 'dm'"})
            return

        if target_type == "dm":
            if not target_email:
                self._send_json(400, {"error": "target_email is required for DM jobs"})
                return
        else:
            if not target_stream or not target_topic:
                self._send_json(400, {"error": "target_stream and target_topic are required"})
                return

        tz = body.get("timezone", "").strip()

        if not tz:
            self._send_json(400, {"error": "timezone is required"})
            return

        try:
            if task_kind == "oneshot":
                run_at = body.get("run_at", "").strip()
                if not run_at:
                    self._send_json(400, {"error": "run_at is required for one-shot jobs"})
                    return
                job_id, _ = add_oneshot_task(
                    scheduler,
                    run_at=run_at,
                    prompt=prompt,
                    tz=tz,
                    target_stream=target_stream,
                    target_topic=target_topic,
                    created_by="dashboard",
                    callback=execute_scheduled_task_dispatch,
                    target_type=target_type,
                    target_email=target_email,
                    display_name=display_name,
                    mention_email=mention_email,
                )
            else:
                cron = body.get("cron", "").strip()
                if not cron:
                    self._send_json(400, {"error": "cron is required for recurring jobs"})
                    return
                job_id, _ = add_scheduled_task(
                    scheduler,
                    cron=cron,
                    prompt=prompt,
                    tz=tz,
                    target_stream=target_stream,
                    target_topic=target_topic,
                    created_by="dashboard",
                    callback=execute_scheduled_task_dispatch,
                    target_type=target_type,
                    target_email=target_email,
                    display_name=display_name,
                    mention_email=mention_email,
                )
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return

        self._send_json(201, {"id": job_id, "status": "created"})

    # ── DELETE /scheduled/{id} ─────────────────────────────────

    def _handle_scheduled_delete(self, job_id: str) -> None:
        listener = self.listener
        scheduler = listener.scheduler
        if not scheduler:
            self._send_json(500, {"error": "scheduler not available"})
            return
        if not _scheduler_running(scheduler):
            self._send_json(503, {"error": "scheduler starting"})
            return

        if cancel_task(scheduler, job_id):
            self._send_json(200, {"status": "deleted"})
        else:
            self._send_json(404, {"error": "not found"})

    # ── DELETE /sessions/{session_id} ─────────────────────────────

    def _handle_session_terminate(self, session_id: str) -> None:
        """Kill an active session by its hex session_id.  The monitor thread handles cleanup."""
        if not session_id:
            self._send_json(400, {"error": "expected /sessions/{session_id}"})
            return
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{8,12}", session_id):
            self._send_json(400, {"error": "invalid session_id format; use GET /sessions to find it"})
            return

        listener = self.listener

        with listener.sessions_lock:
            session = None
            for s in listener.active_sessions.values():
                if s.session_id == session_id:
                    session = s
                    break

        # session.process accessed outside lock — monitor may concurrently reap
        # and remove from active_sessions, but that's safe: terminate()/kill()
        # on an already-exited process is a no-op, and monitor owns all cleanup.
        if session is None:
            self._send_json(404, {"error": "session not found"})
            return

        # Sentinel — process hasn't been spawned yet.
        if session.process is None:
            self._send_json(409, {"error": "session is still starting, try again shortly"})
            return

        pid = session.process.pid
        listener.logger.info("Dashboard terminate: session=%s %s/%s (pid=%s)", session_id, session.stream, session.topic, pid)

        # Stop the systemd transient service first (sandbox mode) —
        # process.terminate() only hits the wrapper, not the inner claude.
        if session.unit_name:
            try:
                subprocess.run(
                    ["systemctl", "stop", f"{session.unit_name}.service"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10,
                )
            except Exception:
                listener.logger.debug("systemctl stop %s failed", session.unit_name, exc_info=True)
        # Terminate the subprocess wrapper; escalate to SIGKILL if needed.
        try:
            session.process.terminate()
            try:
                session.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                session.process.kill()
        except Exception:
            pass

        self._send_json(200, {"status": "terminated"})

    # ── PUT /scheduled/{id} ─────────────────────────────────────

    def _handle_scheduled_update(self, job_id: str) -> None:
        listener = self.listener
        scheduler = listener.scheduler
        if not scheduler:
            self._send_json(500, {"error": "scheduler not available"})
            return
        if not _scheduler_running(scheduler):
            self._send_json(503, {"error": "scheduler starting"})
            return

        try:
            content_len = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(content_len)) if content_len else {}
        except (json.JSONDecodeError, ValueError):
            self._send_json(400, {"error": "invalid JSON body"})
            return

        kwargs: dict[str, str | None] = {}
        for field in ("cron", "prompt", "target_stream", "target_topic",
                       "target_type", "target_email", "display_name",
                       "mention_email", "timezone"):
            if field in body:
                val = body[field]
                kwargs[field] = val.strip() if isinstance(val, str) else val

        if not kwargs:
            self._send_json(400, {"error": "no fields to update"})
            return

        try:
            ok = update_scheduled_task(scheduler, job_id, **kwargs)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})
            return

        if ok:
            self._send_json(200, {"status": "updated"})
        else:
            self._send_json(404, {"error": "not found"})

    # ── GET /static/<filename> ───────────────────────────────────

    _STATIC_CONTENT_TYPES: ClassVar[dict[str, str]] = {
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".ico": "image/x-icon",
        ".png": "image/png",
        ".svg": "image/svg+xml",
    }

    def _handle_static(self, path: str) -> None:
        # Extract filename and reject path traversal
        filename = path[len("/static/"):]
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            self._send_json(404, {"error": "not found"})
            return
        filepath = os.path.join(_STATIC_DIR, filename)
        if not os.path.isfile(filepath):
            self._send_json(404, {"error": "not found"})
            return
        ext = os.path.splitext(filename)[1].lower()
        content_type = self._STATIC_CONTENT_TYPES.get(ext, "application/octet-stream")
        try:
            mode = "rb" if ext in (".ico", ".png") else "r"
            with open(filepath, mode) as f:
                raw = f.read()
            data = raw if isinstance(raw, bytes) else raw.encode()
        except OSError:
            self._send_json(500, {"error": "read error"})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if ext in (".css", ".js"):
            self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ── GET /dashboard ───────────────────────────────────────────

    def _handle_dashboard(self) -> None:
        try:
            self._send_html(200, _render_dashboard())
        except OSError:
            self._send_html(500, "<h1>Dashboard unavailable</h1><p>static/dashboard.html not found</p>")


# ── Dashboard HTML renderer ──────────────────────────────────────────

# ── Favicon ───────────────────────────────────────────────────────────
_FAVICON_BYTES: bytes | None = None
_FAVICON_PATH = os.path.join(os.path.dirname(__file__), "..", "static", "favicon.ico")

def _get_favicon_bytes() -> bytes:
    global _FAVICON_BYTES
    if _FAVICON_BYTES is None:
        try:
            with open(_FAVICON_PATH, "rb") as f:
                _FAVICON_BYTES = f.read()
        except FileNotFoundError:
            _FAVICON_BYTES = b""
    return _FAVICON_BYTES

_MASK_BYTES: bytes | None = None
_MASK_PATH = os.path.join(os.path.dirname(__file__), "..", "maestro.png")

def _get_logo_bytes() -> bytes:
    global _MASK_BYTES
    if _MASK_BYTES is None:
        try:
            with open(_MASK_PATH, "rb") as f:
                _MASK_BYTES = f.read()
        except FileNotFoundError:
            _MASK_BYTES = b""
    return _MASK_BYTES


# Channel color palette for the dashboard
_STREAM_COLORS = [
    '#c2726a', '#c27c6a', '#c2856a', '#c28f6a', '#c2996a',
    '#c2a36a', '#b9c26a', '#a3c26a', '#8fc26a', '#76c26a',
    '#6ac280', '#6ac294', '#6ac2a8', '#6ac2bc', '#6abfc2',
    '#6aa3c2', '#6a8fc2', '#6a76c2', '#806ac2', '#946ac2',
    '#a86ac2', '#bc6ac2', '#c26ab8', '#c26aa4', '#c26a90',
]


_DASHBOARD_HTML: str | None = None
_STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "static")


def _render_dashboard() -> str:
    """Render the dashboard page shell.

    Loads static/dashboard.html (cached) and injects the STREAM_COLORS
    JSON.  JS takes over on load: fetches /sessions for the sidebar,
    /history for completed sessions, and /sessions/{s}/{t} for the
    timeline, refreshing every 5 seconds.
    """
    global _DASHBOARD_HTML
    if _DASHBOARD_HTML is None:
        html_path = os.path.join(_STATIC_DIR, "dashboard.html")
        with open(html_path) as f:
            _DASHBOARD_HTML = f.read()
    return _DASHBOARD_HTML.replace(
        "STREAM_COLORS_PLACEHOLDER", json.dumps(_STREAM_COLORS)
    )


# ── Server startup ───────────────────────────────────────────────────

def start_http_server(listener: ChatListener, port: int) -> threading.Thread:
    """Start the health HTTP server in a daemon thread.

    Args:
        listener: The ChatListener instance for status queries.
        port: TCP port to bind.

    Returns:
        The started daemon thread.
    """
    # Create a handler subclass with the listener attached
    handler_cls = type("BoundHandler", (_Handler,), {"listener": listener})

    class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

    server = _ThreadingHTTPServer(("0.0.0.0", port), handler_cls)

    def _serve() -> None:
        logger.info("HTTP server listening on port %d", port)
        server.serve_forever()

    thread = threading.Thread(target=_serve, daemon=True, name="http-server")
    thread.start()

    # Populate _FIXED_DIRS before starting sizing thread (immutable tuple → thread-safe)
    global _FIXED_DIRS
    if listener.config.sandbox_enabled:
        try:
            home = listener.config.sandbox_user_home
            _FIXED_DIRS = (str(home / ".cache"), str(home / ".claude"))
        except (ImportError, KeyError):
            pass

    # Background collector for per-workspace disk sizes (expensive os.walk)
    sizing_thread = threading.Thread(
        target=_collect_workspace_sizes, args=(listener,),
        daemon=True, name="workspace-sizer",
    )
    sizing_thread.start()

    return thread
