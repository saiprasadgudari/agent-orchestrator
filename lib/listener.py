"""Chat listener — watches for @mentions and spawns Claude Code sessions.

Daemon process that:
- Subscribes to chat platform events via long-polling
- Spawns one Claude Code subprocess per (channel, thread) on @mention
- Enforces a concurrency cap with a FIFO queue for overflow
- Monitors sessions and sends farewell messages on exit
- Cleans up workspaces and log files on shutdown

This module is the thin facade / orchestrator.  Heavy logic lives in:
- lib.session_spawn    — workspace setup, subprocess launch, queue drain
- lib.session_monitor  — staleness watchdog, exit classification, farewell
- lib.chat_helpers    — reactions, DMs, user resolution, message polling
- lib.scheduled_tasks  — APScheduler callback, collision handling, injection
- lib.prompt_builder   — context index fetch/inject
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rich.console import Console

import lib.scheduler as _scheduler_module
from lib.chat import get_client
from lib.chat_helpers import handle_event, react_to_message, remove_reaction, send_admin_message
from lib.config import PROJECT_ROOT, Config, load_auth, load_config
from lib.http_server import start_http_server
from lib.log_parser import parse_log_incremental, session_stats
from lib.models import ActiveSession, QueuedRequest
from lib.orphan_cleanup import start_orphan_cleanup_thread
from lib.scheduled_tasks import execute_scheduled_task, scheduler_rebind_loop
from lib.scheduler import (
    execute_scheduled_task_dispatch,
    init_scheduler,
    migrate_utc_to_local,
    rebind_jobs,
)
from lib.session_history import init_session_db, record_session, recover_orphan_logs
from lib.session_monitor import SessionExitReason, format_duration
from lib.workspace import cleanup_stale_workspaces, cleanup_workspace

console = Console()


# ── JSON Logging ─────────────────────────────────────────────────────


class JSONFormatter(logging.Formatter):
    """Structured JSON log formatter for the file handler."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "message": record.getMessage(),
            "session_id": getattr(record, "session_id", None),
            "stream": getattr(record, "stream", None),
            "topic": getattr(record, "topic", None),
        }
        return json.dumps(entry)


# ── Listener ─────────────────────────────────────────────────────────


class ChatListener:
    """Listens for chat @mentions and spawns Claude Code sessions."""

    def __init__(self, config: Config) -> None:
        self.config = config

        # Logs directory
        self.log_dir = PROJECT_ROOT / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)

        # Chat client — point the local backend at the configured store first.
        os.environ.setdefault("CHAT_STORE_PATH", str(config.chat_store_path))
        os.environ.setdefault("CHAT_BOT_NAME", config.name)
        self.client = get_client(config)
        identity = self.client.identity()
        self.bot_user_id: int = identity.user_id
        self.bot_name: str = identity.name

        # Session tracking — sessions_lock protects BOTH active_sessions AND queue
        self.active_sessions: dict[tuple, ActiveSession] = {}
        self.sessions_lock = threading.Lock()

        # FIFO queue for requests that arrive when at capacity
        self.queue: deque[QueuedRequest] = deque()

        # Init semaphore — limits concurrent session Popen/MCP init to prevent
        # CPU contention that causes MCP tool registration failures.
        # BoundedSemaphore raises ValueError on over-release (fail-loud).
        self.init_semaphore = threading.BoundedSemaphore(
            config.agent.max_concurrent_inits
        )

        # Shutdown flag (threading.Event is future-proof for free-threaded Python)
        self.shutting_down = threading.Event()

        # Restart recovery snapshot path (set by _cleanup_all if sessions were active)
        self._recovery_snapshot: Path | None = None

        # MCP init retry counter: (stream, topic) → attempts. Accessed from
        # monitor threads — safe under CPython GIL (dict read/write is atomic).
        self._mcp_init_retries: dict[tuple, int] = {}

        # Scheduler (APScheduler)
        self.scheduler = None
        if config.scheduler.enabled:
            db_path = str(config.scheduler_db_path)
            self.scheduler = init_scheduler(db_path)

        # Startup timestamp (write-once, no lock needed)
        self.started_at = time.time()

        # Session history DB (persistent across restarts)
        self.session_history_db = str(self.config.memory_path / "session_history.db")

        # User name cache: email → full_name (populated lazily).
        # Accessed from multiple threads (event, spawn, scheduler) — safe
        # under CPython GIL (dict read/write is atomic).
        self._user_name_cache: dict[str, str] = {}

        # Channel privacy cache: stream_id → bool (invite_only).
        # Accessed from multiple threads — safe under CPython GIL.
        self._stream_private: dict[int, bool] = {}

        # User role cache: sender_id → role int (100=Owner..600=Guest).
        self._user_role_cache: dict[int, int] = {}

        # Guest whitelist: frozen set of emails allowed despite Guest role.
        self._guest_whitelist: frozenset[str] = frozenset(
            config.access_control.guest_whitelist
        )

        # Cache system prompt once (not re-read per session).
        # Template {bot_name} so the same prompt works across bot identities.
        system_prompt_path = PROJECT_ROOT / "config" / "system_prompt.md"
        if system_prompt_path.exists():
            self._system_prompt: str | None = system_prompt_path.read_text().replace(
                "{bot_name}", self.bot_name
            )
        else:
            self._system_prompt = None

    # ── Static helpers ──────────────────────────────────────────

    @staticmethod
    def _session_key(stream: str, topic: str) -> tuple:
        """Canonical dedup key for a channel/thread pair."""
        return (stream.lower(), topic.lower())

    # ── Active session count (kept in class — needs sessions_lock) ──

    def _active_count_locked(self) -> int:
        """Count listener-managed sessions.

        Caller MUST hold sessions_lock.

        Sentinels (process=None) count as active since they reserve a slot.
        External claude processes (interactive terminals) are NOT counted —
        the old pgrep-based approach was broken under systemd-run (wrapper
        PIDs don't match the inner claude process, causing double-counting).
        """
        return sum(
            1
            for s in self.active_sessions.values()
            if s.process is None or s.process.poll() is None
        )

    def _chown_dbs(self) -> None:
        """Chown scheduler and session history DBs to the sandbox user.

        Called once at startup so that MCP servers (running as the sandbox
        user inside systemd-run) can write to the shared SQLite databases.
        Covers the main DB file plus WAL/SHM sidecars.
        No-ops when sandbox is disabled (sandbox_enabled = False).
        """
        if not self.config.sandbox_enabled:
            return
        import pwd
        try:
            pw = pwd.getpwnam(self.config.sandbox.user)
        except KeyError:
            return
        db_files = [
            self.config.scheduler_db_path,
            Path(self.session_history_db),
        ]
        for db in db_files:
            for suffix in ("", "-wal", "-shm"):
                p = db.parent / (db.name + suffix)
                if p.exists():
                    try:
                        os.chown(p, pw.pw_uid, pw.pw_gid)
                    except OSError:
                        pass

    # ── Thin delegation to extracted modules ─────────────────────
    #
    # _execute_scheduled_task must stay as a method — APScheduler pickles
    # the callback by qualified module path; the dispatch chain is:
    #   lib.scheduler:execute_scheduled_task_dispatch → _listener_ref._execute_scheduled_task()
    #
    # _send_admin_dm, _react_to_message, _remove_reaction bind common args
    # (client, admin_email, logger) so callers don't thread them separately.

    def _execute_scheduled_task(self, **kwargs: str) -> None:
        execute_scheduled_task(self, **kwargs)

    def _send_admin_dm(self, content: str) -> None:
        send_admin_message(self.client, self.config.agent.admin_email, content, self.logger)

    def _react_to_message(self, message_id: int, emoji_name: str) -> None:
        react_to_message(self.client, message_id, emoji_name, self.logger)

    def _remove_reaction(self, message_id: int, emoji_name: str) -> None:
        remove_reaction(self.client, message_id, emoji_name, self.logger)

    # ── Logging ─────────────────────────────────────────────────

    def _setup_logging(self) -> None:
        """Set up rotating log file (JSON) and console handler for the listener."""
        log_file = self.log_dir / "listener.log"
        handler = RotatingFileHandler(
            log_file,
            maxBytes=self.config.logging.session_log_max_bytes,
            backupCount=self.config.logging.session_log_backup_count,
        )
        handler.setFormatter(JSONFormatter())
        logger = logging.getLogger("maestro")
        logger.setLevel(logging.DEBUG)
        handler.setLevel(logging.INFO)
        logger.addHandler(handler)
        # Console handler keeps human-readable format
        console_handler = logging.StreamHandler()
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
        logger.addHandler(console_handler)
        self.logger = logger
        # Route APScheduler logs (misfires, errors) into maestro handler
        aps_logger = logging.getLogger("apscheduler")
        aps_logger.setLevel(logging.WARNING)
        aps_logger.propagate = False
        aps_logger.addHandler(handler)
        aps_logger.addHandler(console_handler)

    # ── Orphan cleanup (kept — startup-only, platform-specific) ──

    def _kill_orphan_sessions(self) -> tuple[int, list[Path]]:
        """Kill ``claude-session-*`` and ``claude-resume-*`` systemd units from a previous listener run.

        Called at startup before any sessions are spawned, so every
        matching unit is necessarily from a previous run.
        Stops all of them but defers workspace cleanup — callers must
        clean up the returned workspace paths after orphan log recovery
        has had a chance to read ``metadata.json``.

        Returns (units_stopped, list_of_orphan_workspace_paths).
        """
        if not self.config.sandbox_enabled:
            return 0, []

        killed = 0
        orphan_workspaces: list[Path] = []
        try:
            result = subprocess.run(
                ["systemctl", "list-units", "claude-session-*", "claude-resume-*",
                 "--no-pager", "--no-legend", "--plain"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return 0, []

            for line in result.stdout.strip().splitlines():
                parts = line.split()
                if len(parts) < 3:
                    continue
                unit = parts[0]       # includes .service suffix
                active = parts[2]     # "active" / "inactive" / etc.
                if active != "active":
                    continue

                session_id = unit.replace("claude-session-", "").replace(".service", "")
                self.logger.warning("Stopping orphan systemd unit %s", unit)
                try:
                    subprocess.run(
                        ["systemctl", "stop", unit],
                        capture_output=True, timeout=10,
                    )
                    killed += 1
                except Exception:
                    self.logger.debug("Failed to stop %s", unit, exc_info=True)

                workspace = self.config.workspaces_path / session_id
                if workspace.exists():
                    orphan_workspaces.append(workspace)
        except Exception:
            self.logger.debug("Orphan session cleanup failed", exc_info=True)

        return killed, orphan_workspaces

    # ── Signal handling ─────────────────────────────────────────

    def _setup_signal_handlers(self) -> None:
        """Install SIGTERM handler for graceful shutdown."""

        def handler(signum: int, frame: object) -> None:
            console.print("\n[yellow]SIGTERM received — shutting down...[/yellow]")
            self._cleanup_all()
            sys.exit(0)

        signal.signal(signal.SIGTERM, handler)

    # ── Shutdown ────────────────────────────────────────────────

    def _cleanup_all(self) -> None:
        """Terminate every active session and close resources."""
        self.shutting_down.set()

        # Snapshot active sessions for restart recovery before killing anything
        from lib.session_resume import snapshot_active_sessions
        self._recovery_snapshot = snapshot_active_sessions(self)

        # Shutdown scheduler
        if self.scheduler:
            try:
                self.scheduler.shutdown(wait=False)
            except Exception:
                pass

        # Snapshot sessions and clear dict under the lock (fast),
        # then terminate processes outside it (may block on systemctl).
        stopped_sessions = []
        with self.sessions_lock:
            for key in list(self.active_sessions.keys()):
                session = self.active_sessions[key]
                if session.stop_event:
                    session.stop_event.set()
                stopped_sessions.append(session)
            self.active_sessions.clear()

        # Terminate processes outside the lock — systemctl stop can
        # block up to 5s per session, and process.terminate() may also
        # take time.  No thread needs sessions_lock during shutdown.
        for session in stopped_sessions:
            console.print(
                f"[yellow]Terminating:[/yellow] #{session.stream} > {session.topic}"
            )
            if session.unit_name:
                try:
                    subprocess.run(
                        ["systemctl", "stop",
                         f"{session.unit_name}.service"],
                        capture_output=True, timeout=5,
                    )
                except Exception:
                    self.logger.debug("systemctl stop %s failed", session.unit_name, exc_info=True)
            try:
                if session.process:
                    session.process.terminate()
            except Exception:
                pass
            if session.log_handle:
                try:
                    session.log_handle.close()
                except Exception:
                    pass

        # Best-effort cleanup outside the lock — chat API + workspace removal
        dash_url = self.config.agent.dashboard_base_url
        for session in stopped_sessions:
            # ── Listening reaction removal ──
            last_sent_id = None
            last_sent_file = session.workspace / ".last_sent_message_id"
            if last_sent_file.exists():
                try:
                    last_sent_id = int(last_sent_file.read_text().strip())
                except (ValueError, TypeError, OSError):
                    pass
            for msg_id in dict.fromkeys(
                filter(None, [session.trigger_message_id, last_sent_id])
            ):
                self._remove_reaction(msg_id, "ear")

            # ── Farewell message + admin DM ──
            duration = time.time() - session.started_at
            duration_str = format_duration(duration)
            log_file_name = session.log_file.name if session.log_file else "unknown"
            _reboot_url = f"{dash_url.rstrip('/')}/?session={session.session_id}" if session.session_id and dash_url else ""
            if _reboot_url:
                _reboot_trace = f"[[end]]({_reboot_url}) [`{duration_str}`]"
            else:
                _reboot_trace = f"[end] [`{duration_str}`]"
            if not session.stream.startswith("__"):
                try:
                    self.client.post(
                        session.stream,
                        session.topic,
                        f"{_reboot_trace} Session restarted.",
                    )
                except Exception:
                    pass
            location = (
                f"#**{session.stream}>{session.topic}@{session.trigger_message_id}**"
                if session.trigger_message_id
                else f"#**{session.stream}>{session.topic}**"
            )
            self._send_admin_dm(
                f":information_source: Reboot: {location}\n"
                f"Duration: `{duration_str}` | `{log_file_name}`"
            )

            # ── Session history DB ──
            ended_at = time.time()
            tokens: dict = {"input_tokens": 0, "output_tokens": 0,
                            "total_cost_usd": None, "duration_api_ms": None}
            if session.log_file and session.log_file.exists():
                try:
                    log_state = parse_log_incremental(str(session.log_file))
                    stats = session_stats(log_state)
                    tokens["input_tokens"] = stats["input_tokens"]
                    tokens["output_tokens"] = stats["output_tokens"]
                    tokens["total_cost_usd"] = stats["cost_usd"]
                    tokens["duration_api_ms"] = log_state.result_data.get("duration_api_ms")
                except Exception:
                    pass
            try:
                record_session(
                    self.session_history_db,
                    stream=session.stream,
                    topic=session.topic,
                    started_at=session.started_at,
                    ended_at=ended_at,
                    duration_s=duration,
                    exit_reason=SessionExitReason.REBOOT.value,
                    input_tokens=tokens["input_tokens"],
                    output_tokens=tokens["output_tokens"],
                    log_file=str(session.log_file) if session.log_file else "",
                    user_email=session.user_email,
                    session_id=session.session_id,
                    claude_session_id=session.claude_session_id,
                    workspace_path=str(session.workspace),
                    total_cost_usd=tokens.get("total_cost_usd"),
                    duration_api_ms=tokens.get("duration_api_ms"),
                    trigger_message_id=session.trigger_message_id,
                    oauth_email=session.oauth_email,
                    trigger_type=session.trigger_type,
                    trigger_ref=session.trigger_ref,
                    model=session.model,
                )
            except Exception:
                self.logger.exception("Failed to record session history during shutdown")

            if self.config.workspaces.cleanup_on_end and not self._recovery_snapshot:
                cleanup_workspace(session.workspace)

    # ── Entry point ─────────────────────────────────────────────

    def run(self) -> None:
        """Entry point — blocks forever listening for chat events."""
        _scheduler_module._listener_ref = self

        self._setup_logging()

        if self.config.sandbox_enabled and not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") and not load_auth():
            self.logger.error(
                "No OAuth tokens available — sandboxed sessions cannot authenticate. "
                "Run 'claude setup-token' and add the token to config/oauth.yaml."
            )
            raise SystemExit(1)

        # Initialize session history DB
        init_session_db(self.session_history_db)

        # Chown DBs to sandbox user so sessions can write to them.
        # The listener (root) creates them, but MCP servers run as
        # the sandbox user inside systemd-run.
        self._chown_dbs()

        # Bind HTTP early so the dashboard stays live while slower startup/recovery continues.
        http_start_error: OSError | None = None
        try:
            start_http_server(self, self.config.agent.http_port)
        except OSError as exc:
            http_start_error = exc
            self.logger.exception(
                "HTTP server failed to start; continuing pre-scheduler startup before aborting"
            )

        # Kill orphan systemd units BEFORE stale workspace cleanup —
        # otherwise we'd delete workspaces for sessions we haven't stopped yet.
        # Workspace cleanup is deferred until after orphan log recovery so
        # that recover_orphan_logs() can read metadata.json for channel/thread.
        orphan_count, orphan_workspaces = self._kill_orphan_sessions()
        if orphan_count:
            console.print(f"[dim]Stopped {orphan_count} orphan systemd unit(s).[/dim]")

        # Resume sessions from previous restart (before stale cleanup so
        # their workspaces aren't removed).
        from lib.session_resume import recover_from_restart
        recovered = recover_from_restart(self)
        if recovered:
            console.print(f"[dim]Recovered {recovered} session(s) from restart.[/dim]")

        # Housekeeping — stale workspaces (safe now that orphans are stopped).
        # Skip orphan workspaces — they'll be cleaned after log recovery.
        # Skip recovered workspaces — they're actively in use.
        recovered_workspaces = []
        with self.sessions_lock:
            recovered_workspaces = [s.workspace for s in self.active_sessions.values()]
        removed = cleanup_stale_workspaces(
            self.config, exclude=orphan_workspaces + recovered_workspaces,
        )
        if removed:
            console.print(f"[dim]Cleaned up {removed} stale workspace(s).[/dim]")

        # Pre-install npm global packages for MCP servers (eliminates npx
        # concurrency bottleneck at session spawn time).
        from lib.npm_cache import ensure_fresh as _npm_ensure_fresh
        from lib.npm_cache import set_home as _npm_set_home
        _npm_set_home(self.config._sandbox_home)
        _npm_ensure_fresh(max_age_hours=0)

        # Recover orphan session logs (background — doesn't block startup).
        # Runs BEFORE orphan workspaces are cleaned so metadata.json is still
        # available.  Sends admin DMs for recovered orphans.
        def _bg_recover():
            try:
                recovered = recover_orphan_logs(
                    self.session_history_db, str(self.log_dir), logger=self.logger,
                    admin_dm=self._send_admin_dm,
                )
                if recovered:
                    console.print(f"[dim]Recovered {recovered} orphan session log(s).[/dim]")
            except Exception:
                self.logger.exception("Orphan log recovery failed (non-fatal)")
            finally:
                for ws in orphan_workspaces:
                    try:
                        cleanup_workspace(ws)
                    except Exception:
                        self.logger.debug("Failed to clean orphan workspace %s", ws, exc_info=True)
        threading.Thread(target=_bg_recover, daemon=True, name="orphan-recovery").start()

        # Background threads
        start_orphan_cleanup_thread()
        if http_start_error is not None:
            raise http_start_error

        # Start scheduler, rebind existing jobs, and start periodic rebind thread
        if self.scheduler:
            self.scheduler.start()
            rebind_jobs(self.scheduler, execute_scheduled_task_dispatch)
            self.logger.info("Scheduler started (db: %s)", self.config.scheduler_db_path)

            # Migrate legacy UTC cron jobs to the configured timezone
            agent_tz = self.config.agent.timezone or "America/Los_Angeles"
            migrated, details = migrate_utc_to_local(self.scheduler, agent_tz)
            if migrated:
                self.logger.info("Migrated %d cron job(s) from UTC to %s", migrated, agent_tz)
                for name, old, new in details:
                    self.logger.info("  %s: [%s] UTC → [%s] %s", name, old, new, agent_tz)

            threading.Thread(
                target=lambda: scheduler_rebind_loop(self),
                daemon=True,
                name="scheduler-rebind",
            ).start()

        # Transcript poller — detects meeting transcripts in the drive.
        # Requires the bot to be added as an attendee on calendar events
        # (searches the bot's primary calendar). No events found → fallback routing.
        if self.config.agent.transcript_polling:
            try:
                from lib.transcript_poller import start_transcript_poller
                start_transcript_poller(self)
                self.logger.info("Transcript poller started")
            except Exception:
                self.logger.exception("Failed to start transcript poller (non-fatal)")

        # Startup banner
        console.print(f"\n[bold blue]{self.bot_name} Listener[/bold blue]")
        console.print(f"  Bot:           {self.bot_name}")
        console.print(f"  Max sessions:  {self.config.agent.max_concurrent_sessions}")
        console.print(f"  Max inits:     {self.config.agent.max_concurrent_inits}")
        console.print(f"  HTTP:          http://127.0.0.1:{self.config.agent.http_port}")
        console.print(f"  Sandbox:       {'enabled' if self.config.sandbox_enabled else 'disabled'}")
        console.print(f"  Workspaces:    {self.config.workspaces_path}")
        console.print(f"  Logs:          {self.log_dir}")
        console.print("[dim]Waiting for @mentions...[/dim]\n")

        self._setup_signal_handlers()

        try:
            self.client.listen(lambda event: handle_event(self, event))
        except KeyboardInterrupt:
            console.print("\n[yellow]Shutting down...[/yellow]")
            self._cleanup_all()


# ── Module entry point ───────────────────────────────────────────────


if __name__ == "__main__":
    config = load_config()
    listener = ChatListener(config)
    listener.run()
