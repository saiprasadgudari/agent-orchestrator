"""Session monitor — watches a Claude Code subprocess and handles exit cleanup.

Extracted from listener.py to keep the ChatListener class focused on
event handling and session spawning.
"""

from __future__ import annotations

import json
import random
import subprocess
import time
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console

from lib.log_parser import extract_init_tools, parse_log_incremental, session_stats
from lib.session_history import record_session
from lib.workspace import cleanup_workspace

if TYPE_CHECKING:
    from lib.listener import ChatListener

console = Console()


# ── Enums ────────────────────────────────────────────────────────────


class SessionExitReason(Enum):
    """Why a Claude Code session ended."""

    CLEAN = "clean"           # .clean_exit marker found
    TIMEOUT = "timeout"       # Stale-killed by watchdog (no output for too long)
    ABANDONED = "abandoned"   # Exit code 0 but no .clean_exit (model bailed)
    CRASHED = "crashed"       # Non-zero exit code
    TERMINATED = "terminated" # Killed by signal/shutdown
    REBOOT = "reboot"         # Listener restarting — session killed cleanly
    RATE_LIMITED = "rate_limited"  # API rate limit rejection


# ── Helpers ──────────────────────────────────────────────────────────


def classify_exit(code: int, clean_exit_marker: bool) -> SessionExitReason:
    """Determine why a session ended.

    Handles both direct signal kills (negative return codes from Python's
    subprocess) and systemd-run --pipe exits (128+signal, e.g. 143 for
    SIGTERM, 137 for SIGKILL).
    """
    if clean_exit_marker:
        return SessionExitReason.CLEAN
    # Direct signal kill: Python subprocess returns -signum
    if code < 0:
        return SessionExitReason.TERMINATED
    # systemd-run --pipe wrapper: exits with 128+signum
    if code > 128:
        return SessionExitReason.TERMINATED
    if code != 0:
        return SessionExitReason.CRASHED
    return SessionExitReason.ABANDONED


class RateLimitInfo:
    """Parsed rate-limit event from a session log."""

    __slots__ = ("detail", "resets_at")

    def __init__(self, detail: str, resets_at: float | None = None):
        self.detail = detail
        self.resets_at = resets_at


def detect_rate_limit(log_file: Path | None) -> RateLimitInfo | None:
    """Check if a session log contains a rate_limit_event, return info or None."""
    if not log_file or not log_file.exists():
        return None
    try:
        with open(log_file, errors="replace") as f:
            for line in f:
                if '"rate_limit_event"' not in line:
                    continue
                data = json.loads(line)
                if data.get("type") != "rate_limit_event":
                    continue
                info = data.get("rate_limit_info", {})
                resets_at = info.get("resetsAt")
                limit_type = info.get("rateLimitType", "unknown")
                if resets_at:
                    reset_dt = datetime.fromtimestamp(resets_at, tz=UTC)
                    reset_str = reset_dt.strftime("%b %-d %-I%p UTC")
                    return RateLimitInfo(f"{limit_type}, resets {reset_str}", float(resets_at))
                return RateLimitInfo(limit_type)
    except Exception:
        pass
    return None


def format_duration(seconds: float) -> str:
    """Human-readable duration string."""
    mins, secs = divmod(int(seconds), 60)
    if mins >= 60:
        hrs, mins = divmod(mins, 60)
        return f"{hrs}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


# ── Monitor ──────────────────────────────────────────────────────────


def monitor_session(
    listener: ChatListener,
    key: tuple,
    process: subprocess.Popen,
    workspace: Path,
    stream: str,
    topic: str,
    log_file: Path,
    trigger_message_id: int | None = None,
    unit_name: str | None = None,
) -> None:
    """Wait for a session process to exit, kill if stale."""
    # Watchdog must exceed CLAUDE_CODE_STREAM_CLOSE_TIMEOUT so we never
    # kill a session Claude itself still considers alive.  +10 min margin.
    try:
        stream_ms = int(listener.config.claude.env.get(
            "CLAUDE_CODE_STREAM_CLOSE_TIMEOUT", "10800000"))
    except (ValueError, TypeError):
        stream_ms = 10800000
    stale_seconds = max(stream_ms // 1000 + 600, 600)  # floor 10 min
    poll_interval = 60    # check every minute
    stale_killed = False

    # session_id == claude_session_id (unified via --session-id at spawn).
    with listener.sessions_lock:
        session_ref = listener.active_sessions.get(key)
        claude_sid = session_ref.claude_session_id if session_ref else ""

    # Poll for MCP tool validation — the init event contains the tool
    # manifest.  Claude Code (Node.js) block-buffers stdout when redirected
    # to a file, so the init event may take several seconds to appear.
    # Failed MCP servers can take 10-15s to time out.  Poll ~60s total.
    if log_file:
        for delay in (0.5, 1, 2, 2, 2, 3, 3, 3, 3, 5, 5, 5, 5, 5, 5, 5, 5):
            time.sleep(delay)
            if process.poll() is not None:
                break
            init_tools = extract_init_tools(log_file)
            if not init_tools:
                continue
            if not any(t in init_tools for t in ("set_context", "reply", "listen")):
                retry_count = listener._mcp_init_retries.get(key, 0) + 1
                listener._mcp_init_retries[key] = retry_count
                listener.logger.error(
                    "chat MCP tools missing from init for #%s > %s (attempt %d/3)",
                    stream, topic, retry_count,
                )
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()

                if retry_count <= 3 and not listener.shutting_down.is_set():
                    with listener.sessions_lock:
                        session_ref = listener.active_sessions.get(key)
                        if session_ref and session_ref.init_semaphore_held:
                            session_ref.init_semaphore_held = False
                            listener.init_semaphore.release()
                        session = listener.active_sessions.pop(key, None)
                        if session and session.stop_event:
                            session.stop_event.set()
                    if session and session.log_handle:
                        try:
                            session.log_handle.close()
                        except Exception:
                            pass
                    backoff = 5 * retry_count
                    listener.logger.info(
                        "MCP init retry for #%s > %s in %ds",
                        stream, topic, backoff,
                    )
                    time.sleep(backoff)
                    from lib.session_spawn import spawn_session
                    spawn_session(
                        listener, stream, topic,
                        session.user_email if session else "",
                        trigger_message_id=trigger_message_id,
                        trigger_type=session.trigger_type if session else "",
                        trigger_ref=session.trigger_ref if session else "",
                    )
                    return
            else:
                listener._mcp_init_retries.pop(key, None)
            break

    # ── Release init semaphore (init phase complete) ────────
    with listener.sessions_lock:
        session_ref = listener.active_sessions.get(key)
        if session_ref and session_ref.init_semaphore_held:
            session_ref.init_semaphore_held = False
            listener.init_semaphore.release()

    while True:
        try:
            process.wait(timeout=poll_interval)
            break  # process exited naturally
        except subprocess.TimeoutExpired:
            pass  # still running — check staleness

        # Check if log file has been written to recently
        if log_file and log_file.exists():
            try:
                last_modified = log_file.stat().st_mtime
                idle_seconds = time.time() - last_modified
                # If claude wrote .clean_exit, work is done — use a short
                # grace period for process cleanup instead of the full
                # stale timeout.  Prevents zombie wrappers from holding
                # the thread slot (and eating follow-up @mentions) for hours.
                effective_timeout = stale_seconds
                if (workspace / ".clean_exit").exists():
                    effective_timeout = 120  # 2 min grace for cleanup
                if idle_seconds > effective_timeout:
                    listener.logger.warning(
                        "Session %s stale (no output for %ds), terminating",
                        key, int(idle_seconds),
                    )
                    stale_killed = True
                    # Kill the systemd transient service first — process.terminate()
                    # only hits the systemd-run --pipe wrapper, not the actual claude
                    # process running inside the service.
                    if unit_name:
                        try:
                            subprocess.run(
                                ["systemctl", "stop",
                                 f"{unit_name}.service"],
                                capture_output=True, timeout=10,
                            )
                        except Exception:
                            listener.logger.debug("systemctl stop %s failed", unit_name, exc_info=True)
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    break
            except OSError:
                pass  # stat failed, skip this check

    code = process.returncode

    # If the listener is shutting down, _cleanup_all() already handled
    # reactions, farewell, and workspace cleanup.  Don't send garbage
    # metrics (session data was cleared from active_sessions).
    if listener.shutting_down.is_set():
        # Safety-net: release init semaphore if still held (e.g. process
        # crashed during init before polling loop completed).
        with listener.sessions_lock:
            session_ref = listener.active_sessions.get(key)
            if session_ref and session_ref.init_semaphore_held:
                session_ref.init_semaphore_held = False
                listener.init_semaphore.release()
        return

    clean_exit_marker = (workspace / ".clean_exit").exists()
    reason = classify_exit(code, clean_exit_marker)
    if stale_killed and not clean_exit_marker:
        reason = SessionExitReason.TIMEOUT

    # Auto-resume ABANDONED sessions (model exited without end_session)
    if reason == SessionExitReason.ABANDONED and claude_sid:
        with listener.sessions_lock:
            session_ref = listener.active_sessions.get(key)
            resume_attempts = getattr(session_ref, 'resume_attempts', 0) if session_ref else 0

        if resume_attempts < 1:
            listener.logger.info(
                "Auto-resuming ABANDONED session: #%s > %s (attempt %d)",
                stream, topic, resume_attempts + 1,
            )
            try:
                from lib.session_resume import resume_session
                resumed = resume_session(
                    listener, key, stream, topic, workspace, claude_sid,
                    log_file, trigger_message_id, unit_name,
                    resume_attempts + 1,
                )
                if resumed:
                    return
            except Exception:
                listener.logger.exception("Auto-resume failed for #%s > %s", stream, topic)

    # Grab session metadata before cleanup
    with listener.sessions_lock:
        if listener.shutting_down.is_set():
            # _cleanup_all() handles farewell, DB record, and workspace.
            # Safety-net: release init semaphore if still held.
            session_ref = listener.active_sessions.get(key)
            if session_ref and session_ref.init_semaphore_held:
                session_ref.init_semaphore_held = False
                listener.init_semaphore.release()
            return
        session_ref = listener.active_sessions.get(key)
        log_file_name = session_ref.log_file.name if session_ref and session_ref.log_file else "unknown"
        started_at = session_ref.started_at if session_ref else time.time()
        session_user_email = session_ref.user_email if session_ref else ""
        session_id = session_ref.session_id if session_ref else ""
        oauth_email = session_ref.oauth_email if session_ref else ""
        trigger_type = session_ref.trigger_type if session_ref else ""
        trigger_ref = session_ref.trigger_ref if session_ref else ""
        # Model requested at spawn (A/B arm) — not re-parsed from the log echo.
        session_model = session_ref.model if session_ref else ""

    duration = time.time() - started_at
    duration_str = format_duration(duration)

    # ── Token tracking (single parse) ────────────────────────
    tokens: dict = {"input_tokens": 0, "output_tokens": 0,
                    "total_cost_usd": None, "duration_api_ms": None}
    token_info = ""
    if log_file and log_file.exists():
        try:
            log_state = parse_log_incremental(str(log_file))
            stats = session_stats(log_state)
            tokens["input_tokens"] = stats["input_tokens"]
            tokens["output_tokens"] = stats["output_tokens"]
            tokens["total_cost_usd"] = stats["cost_usd"]
            tokens["duration_api_ms"] = log_state.result_data.get("duration_api_ms")
            if tokens["input_tokens"] > 0:
                token_info = f" | Tokens: {tokens['input_tokens']}in/{tokens['output_tokens']}out"
        except Exception:
            pass

    # ── Detect rate-limit crashes ────────────────────────────
    rate_limit_detail = None
    if reason == SessionExitReason.CRASHED:
        rl_info = detect_rate_limit(log_file)
        if rl_info:
            reason = SessionExitReason.RATE_LIMITED
            rate_limit_detail = rl_info.detail
            if oauth_email and rl_info.resets_at:
                from lib.config import mark_rate_limited
                mark_rate_limited(oauth_email, rl_info.resets_at)

    # ── Persist to session history DB ─────────────────────────
    ended_at = time.time()
    try:
        record_session(
            listener.session_history_db,
            stream=stream,
            topic=topic,
            started_at=started_at,
            ended_at=ended_at,
            duration_s=duration,
            exit_reason=reason.value,
            input_tokens=tokens["input_tokens"],
            output_tokens=tokens["output_tokens"],
            log_file=str(log_file) if log_file else "",
            user_email=session_user_email,
            session_id=session_id,
            claude_session_id=claude_sid,
            workspace_path=str(workspace),
            total_cost_usd=tokens.get("total_cost_usd"),
            duration_api_ms=tokens.get("duration_api_ms"),
            trigger_message_id=trigger_message_id,
            oauth_email=oauth_email,
            trigger_type=trigger_type,
            trigger_ref=trigger_ref,
            model=session_model,
        )
    except Exception:
        listener.logger.exception("Failed to record session history")

    # ── Clean up listening reaction (may be stuck if process died mid-listen)
    last_sent_id = None
    last_sent_file = workspace / ".last_sent_message_id"
    if last_sent_file.exists():
        try:
            last_sent_id = int(last_sent_file.read_text().strip())
        except (ValueError, TypeError, OSError):
            pass
    for msg_id in dict.fromkeys(filter(None, [trigger_message_id, last_sent_id])):
        listener._remove_reaction(msg_id, "ear")

    # ── Build dashboard trace link for farewell messages ─
    dash_url = listener.config.agent.dashboard_base_url
    dash_session_url = f"{dash_url.rstrip('/')}/?session={session_id}" if session_id and dash_url else ""

    def _trace(icon: str, time_s: str) -> str:
        if dash_session_url:
            return f"[[{icon}]]({dash_session_url}) [`{time_s}`]"
        return f"[{icon}] [`{time_s}`]"

    # ── Farewell: reaction for clean, text message for errors ─
    label = ""
    if reason == SessionExitReason.CLEAN:
        # Prefer reacting on the bot's last message (visible to users)
        react_target = last_sent_id or trigger_message_id  # None for scheduled tasks (no reaction needed)
        if react_target:
            listener._react_to_message(react_target, "wave")
            listener._react_to_message(react_target, random.choice(["smoking", "cocktail", "gamble", "tada"]))
    else:
        farewell_labels = {
            SessionExitReason.TIMEOUT:      f"Timed out: ({format_duration(stale_seconds)}+).",
            SessionExitReason.ABANDONED:    "Session ended without an explicit close.",
            SessionExitReason.CRASHED:      f"Crashed: (ERR {code})?",
            SessionExitReason.TERMINATED:   f"Terminated: (ERR {code}).",
            SessionExitReason.RATE_LIMITED: "Claude API limit.",
        }
        label = farewell_labels.get(reason, f"Exit: ({code}).")
        farewell = f"{_trace('end', duration_str)} {label}"

        # Skip farewell for synthetic channels (e.g. DM scheduled jobs)
        if not stream.startswith("__"):
            try:
                listener.client.post(stream, topic, farewell)
            except Exception:
                pass  # best-effort

    # DM admin on non-clean exits
    if reason != SessionExitReason.CLEAN:
        location = f"#**{stream}>{topic}@{trigger_message_id}**" if trigger_message_id else f"#**{stream}>{topic}**"
        detail_parts = [f"Exit code: `{code}` | Duration: `{duration_str}` | `{log_file_name}`{token_info}"]
        if rate_limit_detail:
            detail_parts.append(f"Rate limit: {rate_limit_detail}")
        if oauth_email and reason == SessionExitReason.RATE_LIMITED:
            detail_parts.append(f"OAuth: {oauth_email}")
        listener._send_admin_dm(
            f":warning: {label} {location}\n" + "\n".join(detail_parts)
        )

    # ── Cleanup ──────────────────────────────────────────────
    # Signal poller before pop (matches _cleanup_all ordering).
    with listener.sessions_lock:
        session = listener.active_sessions.get(key)
        if session and session.stop_event:
            session.stop_event.set()
        listener.active_sessions.pop(key, None)

    if session and session.stop_event:
        time.sleep(0.2)  # let poller drain (mid-write or mid-API-call)

    if session and session.log_handle:
        try:
            session.log_handle.close()
        except Exception:
            pass

    if listener.config.workspaces.cleanup_on_end:
        cleanup_workspace(workspace)

    console.print(
        f"[dim]Session ended ({reason.value}):[/dim] "
        f"#{stream} > {topic} ({duration_str}{token_info})"
    )
    listener.logger.info(
        "Session ended (%s): #%s > %s (%s%s)",
        reason.value, stream, topic, duration_str, token_info,
        extra={"stream": stream, "topic": topic},
    )

    # ── Release init semaphore (safety net) ───────────────────
    # Normally released after MCP tool validation above.
    # This catches edge cases where the session exited before
    # the polling loop ran (fast crash).
    if session and session.init_semaphore_held:
        session.init_semaphore_held = False
        listener.init_semaphore.release()

    # ── Drain queue ──────────────────────────────────────────
    # MUST be after init semaphore release — drain_queue calls
    # spawn_session which acquires init_semaphore.  Releasing
    # after would self-deadlock this monitor thread.
    if not listener.shutting_down.is_set():
        from lib.session_spawn import drain_queue
        drain_queue(listener)
