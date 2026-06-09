"""Scheduled-task helpers extracted from ChatListener.

Pure functions (plus one loop) that operate on the listener instance
passed as the first argument.  The APScheduler pickle dispatch chain
is unchanged: ``lib.scheduler:execute_scheduled_task_dispatch`` calls
``_listener_ref._execute_scheduled_task(**kwargs)`` which is a thin
shim on ChatListener that delegates here.
"""

from __future__ import annotations

import fcntl
import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lib.listener import ChatListener


# ── Helpers ──────────────────────────────────────────────────────


def scheduled_task_blocked(
    listener: ChatListener, stream: str, topic: str, prompt: str,
) -> tuple[Path | None, threading.Event | None]:
    """Check if a session is already active for the target channel/thread.

    Returns (workspace, stop_event) if blocked (collision),
    (None, None) if the target is free.
    """
    key = listener._session_key(stream, topic)
    with listener.sessions_lock:
        if key not in listener.active_sessions:
            return None, None
        session = listener.active_sessions[key]
        if session.process is not None and session.process.poll() is not None:
            # Process is dead — not actually blocked
            return None, None
        workspace = session.workspace
        stop_event = session.stop_event
    listener.logger.warning(
        "Scheduled task deferred (session active): #%s > %s — %s",
        stream, topic, prompt[:60],
    )
    return workspace, stop_event


def inject_into_session(
    workspace: Path,
    context: str,
    stop_event: threading.Event | None = None,
    logger: logging.Logger | None = None,
) -> bool:
    """Write context into .listen_interrupt for delivery to the active session.

    Single file serves two complementary consumers:
    - the chat MCP server's listen() polls for it and returns content immediately
    - PostToolUse hook (chat_poll.sh) reads it after any tool call

    The two consumers are mutually exclusive (session is either in
    listen() or actively making tool calls), so the first to consume
    the file wins and the other sees nothing.  No double delivery.

    If the file already exists (multiple cron fires before consumption),
    appends the new context.  Uses fcntl.flock to serialize concurrent
    writers.

    Returns True on success, False on failure (including if the session
    is already shutting down).
    """
    _log = logger or logging.getLogger(__name__)

    if stop_event is not None and stop_event.is_set():
        _log.debug(
            "Skipping deferred injection — session already stopping: %s",
            workspace,
        )
        return False

    if not workspace.is_dir():
        _log.debug(
            "Skipping deferred injection — workspace not ready: %s",
            workspace,
        )
        return False

    interrupt_path = workspace / ".listen_interrupt"
    tmp_path = workspace / ".listen_interrupt.tmp"
    lock_path = workspace / ".listen_interrupt.lock"

    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)

            try:
                existing = interrupt_path.read_text()
                merged = existing + "\n\n" + context
            except FileNotFoundError:
                merged = context

            tmp_path.write_text(merged)
            os.replace(tmp_path, interrupt_path)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return True
    except FileNotFoundError:
        _log.debug(
            "Deferred injection lost — workspace vanished (race with cleanup): %s",
            workspace,
        )
        return False
    except Exception:
        _log.warning(
            "Failed to inject deferred context into workspace %s",
            workspace, exc_info=True,
        )
        return False


def build_deferred_context(prompt: str, display_name: str, created_by: str) -> str:
    """Build additionalContext for a deferred scheduled task injection."""
    from lib.security import wrap_external_content
    wrapped = wrap_external_content(prompt, "deferred_scheduled_task")
    return (
        f"[DEFERRED SCHEDULED TASK]\n"
        f"A scheduled task arrived during your active session. "
        f"Complete it this session — now, after your current work, or via a subagent.\n"
        f"\n"
        f"Task: {display_name} (created by: {created_by})\n"
        f"{wrapped}\n"
        f"[END DEFERRED TASK]"
    )


# ── Main execution callback ─────────────────────────────────────


def execute_scheduled_task(listener: ChatListener, **kwargs: str) -> None:
    """Callback invoked by APScheduler for each scheduled task.

    Spawns a session targeting the configured channel/thread
    with the task prompt, or sends a DM if target_type is "dm".
    """
    from lib.chat_helpers import resolve_user_name

    prompt = kwargs.get("prompt", "")
    target_type = kwargs.get("target_type", "stream")
    created_by = kwargs.get("created_by", "scheduler")
    mention_email = kwargs.get("mention_email", "")
    display_name = kwargs.get("display_name", prompt[:80])
    skip_memory = kwargs.get("skip_memory", "") == "true"
    job_id = kwargs.get("job_id", "")

    if target_type == "dm":
        target_email = kwargs.get("target_email", "")
        if not target_email:
            listener.logger.error("DM scheduled task missing target_email")
            return

        listener.logger.info(
            "Executing DM scheduled task: %s -> %s",
            prompt[:60],
            target_email,
        )

        # Resolve @-mention target for DM tasks
        mention_line = ""
        if mention_email and "@" in mention_email:
            mention_name = resolve_user_name(
                listener.client, mention_email,
                listener._user_name_cache, listener.logger,
            )
            mention_line = f"Mention @**{mention_name}** when posting results. "

        # Use a synthetic channel/thread so the session has a workspace key
        dm_stream = "__scheduled__"
        dm_topic = f"dm-{target_email}"

        # Check for active session collision before spawning
        blocked_workspace, blocked_stop = scheduled_task_blocked(
            listener, dm_stream, dm_topic, prompt,
        )
        if blocked_workspace:
            # Post bypass notice as DM (human-facing visibility)
            try:
                listener.client.dm(
                    [target_email],
                    f":information_source: `{display_name.replace(chr(96), chr(39))}` is already running — your request is queued.",
                )
            except Exception:
                listener.logger.debug("Failed to send DM bypass notice", exc_info=True)
            # Inject prompt into active session as soft backchannel
            context = build_deferred_context(prompt, display_name, created_by)
            inject_into_session(blocked_workspace, context, blocked_stop, logger=listener.logger)
            return

        from lib.security import wrap_external_content
        wrapped_prompt = wrap_external_content(prompt, "scheduled_task_prompt")
        startup_prompt = (
            f"{mention_line}"
            f"Execute this task and send the result as a DM to {target_email} "
            f'using send_direct_message(). After completing the task, call end_session(""). '
            f"Task:\n{wrapped_prompt}"
        )

        from lib.session_spawn import spawn_session
        try:
            spawn_session(
                listener, dm_stream, dm_topic, created_by,
                prompt_override=startup_prompt,
                skip_memory=skip_memory,
                trigger_ref=job_id,
                display_name=display_name,
            )
        except Exception as exc:
            listener.logger.exception("DM scheduled task failed: %s", exc)
            listener._send_admin_dm(
                f":warning: DM scheduled task failed\n"
                f"Prompt: {prompt[:100]}\n"
                f"Target: DM {target_email}\n"
                f"Error: {exc}"
            )
    else:
        target_stream = kwargs.get("target_stream", "")
        target_topic = kwargs.get("target_topic", "")

        if not target_stream or not target_topic:
            listener.logger.error("Scheduled task missing target stream/topic")
            return

        listener.logger.info(
            "Executing scheduled task: %s -> #%s > %s",
            prompt[:60],
            target_stream,
            target_topic,
        )

        # Check for active session collision before spawning
        blocked_workspace, blocked_stop = scheduled_task_blocked(
            listener, target_stream, target_topic, prompt,
        )
        if blocked_workspace:
            # Post bypass notice to the target thread (human-facing visibility)
            try:
                listener.client.post(
                    target_stream,
                    target_topic,
                    f":information_source: `{display_name.replace(chr(96), chr(39))}` is already running — your request is queued.",
                )
            except Exception:
                listener.logger.debug("Failed to send stream bypass notice", exc_info=True)
            # Inject prompt into active session as soft backchannel
            context = build_deferred_context(prompt, display_name, created_by)
            inject_into_session(blocked_workspace, context, blocked_stop, logger=listener.logger)
            return

        from lib.session_spawn import spawn_session
        try:
            spawn_session(
                listener, target_stream, target_topic, created_by,
                prompt_override=prompt, mention_email=mention_email,
                skip_memory=skip_memory,
                trigger_ref=job_id,
                display_name=display_name,
            )
        except Exception as exc:
            listener.logger.exception("Scheduled task failed: %s", exc)
            listener._send_admin_dm(
                f":warning: Scheduled task failed\n"
                f"Prompt: {prompt[:100]}\n"
                f"Target: #**{target_stream}>{target_topic}**\n"
                f"Error: {exc}"
            )


# ── Periodic rebind loop ────────────────────────────────────────


def scheduler_rebind_loop(listener: ChatListener) -> None:
    """Periodically sync external jobs, rebind placeholders, and clean up.

    APScheduler 3.x doesn't detect jobs added externally to the SQLite
    store by other processes (MCP servers).  This loop forces the
    scheduler to re-read the jobstore and wake up to process any
    newly due jobs every cycle.
    """
    from lib.scheduler import cleanup_fired_oneshots, execute_scheduled_task_dispatch, rebind_jobs

    while not listener.shutting_down.is_set():
        listener.shutting_down.wait(timeout=15)
        if listener.shutting_down.is_set() or not listener.scheduler:
            break
        try:
            rebound = rebind_jobs(listener.scheduler, execute_scheduled_task_dispatch)
            if rebound:
                listener.logger.info("Periodic rebind: rebound %d job(s)", rebound)
            cleaned = cleanup_fired_oneshots(listener.scheduler)
            if cleaned:
                listener.logger.info("Cleaned up %d fired one-shot job(s)", cleaned)
            # Force scheduler to re-check due jobs (picks up
            # externally added jobs from MCP server processes)
            listener.scheduler.wakeup()
        except Exception:
            listener.logger.exception("Error in scheduler rebind loop")
