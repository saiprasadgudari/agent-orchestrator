"""Session resume — re-spawns a Claude Code session with --resume."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from lib.config import PROJECT_ROOT, load_auth_with_email
from lib.models import ActiveSession
from lib.workspace import chown_workspace

if TYPE_CHECKING:
    from lib.listener import ChatListener


def _notify_resume_init_timeout(
    listener: ChatListener,
    timeout_seconds: int,
    stream: str,
    topic: str,
    resume_attempt: int,
    trigger_type: str,
    trigger_ref: str,
) -> None:
    """Best-effort admin and channel notification for dropped resume attempts."""
    try:
        listener._send_admin_dm(
            f":warning: Session resume init semaphore timeout\n"
            f"Timeout: {timeout_seconds}s\n"
            f"Stream/topic: #{stream} > {topic}\n"
            f"Resume attempt: {resume_attempt}\n"
            f"Trigger type: {trigger_type or '(none)'}\n"
            f"Trigger ref: {trigger_ref or '(none)'}"
        )
    except Exception:
        listener.logger.debug("Admin DM failed for resume init semaphore timeout", exc_info=True)
    if not stream.startswith("__"):
        label = topic.replace("`", "'")
        try:
            listener.client.post(stream, topic, f":hourglass: `{label}` timed out before starting.")
        except Exception:
            listener.logger.debug("Stream timeout notice failed for #%s > %s", stream, topic, exc_info=True)


def resume_session(
    listener: ChatListener,
    key: tuple,
    stream: str,
    topic: str,
    workspace: Path,
    claude_session_id: str,
    log_file: Path,
    trigger_message_id: int | None,
    unit_name: str | None,
    resume_attempt: int,
) -> bool:
    """Re-spawn a Claude Code session with --resume in the same workspace.

    Returns True if the session was successfully re-spawned.
    """
    if not claude_session_id:
        listener.logger.warning("Cannot resume — no claude_session_id")
        return False

    _oauth_email, token = load_auth_with_email()
    if not token:
        listener.logger.warning("Cannot resume — no OAuth token available")
        return False

    prompt_file = workspace / ".prompt"
    prompt_file.write_text(
        "You exited without calling end_session() or listen(). "
        "Your full conversation context has been preserved. "
        "Continue your work — call listen() when waiting for follow-up, "
        'or end_session("") when done.'
    )

    claude_bin = (
        shutil.which(listener.config.claude.command)
        or shutil.which("claude")
        or listener.config.claude.command
    )
    inner_parts = [shlex.quote(claude_bin)]
    for flag in listener.config.claude.flags:
        inner_parts.append(shlex.quote(flag))

    mcp_json = workspace / "mcp.json"
    if mcp_json.exists():
        inner_parts.extend(["--mcp-config", shlex.quote(str(mcp_json))])
    inner_parts.extend(["--setting-sources", "'project'"])

    sys_prompt_file = workspace / ".system_prompt"
    if sys_prompt_file.exists():
        inner_parts.extend([
            "--append-system-prompt-file",
            shlex.quote(str(sys_prompt_file)),
        ])

    inner_parts.extend(["--resume", shlex.quote(claude_session_id)])
    inner_parts.extend(["-p", f'< {shlex.quote(str(prompt_file))}'])
    cmd: list[str] = ["bash", "-c", " ".join(inner_parts)]

    env = os.environ.copy()
    ws_venv_bin = workspace / ".venv" / "bin"
    if ws_venv_bin.is_dir():
        env["PATH"] = f"{ws_venv_bin}:{env.get('PATH', '')}"
    env["WORKSPACE_PATH"] = str(workspace)
    env["CHAT_STORE_PATH"] = str(listener.config.chat_store_path)
    env["BOT_USER_ID"] = str(listener.bot_user_id)

    with listener.sessions_lock:
        session_ref = listener.active_sessions.get(key)
        if not session_ref:
            listener.logger.warning("Cannot resume — session already cleaned up from active_sessions")
            return False
        env["SESSION_ID"] = session_ref.session_id
        env["SESSION_USER_EMAIL"] = session_ref.user_email or ""
        session_trigger_type = session_ref.trigger_type
        session_trigger_ref = session_ref.trigger_ref
        if session_ref.trigger_message_id is not None:
            env["TRIGGER_MESSAGE_ID"] = str(session_ref.trigger_message_id)

    for k, v in listener.config.claude.env.items():
        env[k] = v
    if listener.config.agent.timezone:
        env["DISPLAY_TIMEZONE"] = listener.config.agent.timezone
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token

    if listener.config.sandbox_enabled:
        from lib.session_spawn import _writable_path_prop
        home = listener.config.sandbox_user_home
        resume_unit = f"claude-resume-{session_ref.session_id if session_ref else int(time.time())}"
        sandbox_prefix = [
            "systemd-run", "--pipe",
            f"--uid={listener.config.sandbox.user}",
            f"--unit={resume_unit}",
            f"--working-directory={workspace}",
            "--property=ProtectSystem=strict",
            "--property=ProtectHome=read-only",
            "--property=NoNewPrivileges=yes",
            "--property=PrivateTmp=yes",
            f"--property=TemporaryFileSystem={PROJECT_ROOT}:ro",
            f"--property=BindReadOnlyPaths={PROJECT_ROOT / 'lib'}",
            f"--property=BindReadOnlyPaths={PROJECT_ROOT / 'tools'}",
            f"--property=BindReadOnlyPaths={PROJECT_ROOT / '.venv'}",
            f"--property=BindReadOnlyPaths={PROJECT_ROOT / 'pyproject.toml'}",
            f"--property=BindReadOnlyPaths={PROJECT_ROOT / 'uv.lock'}",
            f"--property=BindReadOnlyPaths={PROJECT_ROOT / '.python-version'}",
            _writable_path_prop(listener.config.memory_path),
            _writable_path_prop(workspace),
        ]
        # The chat store lives under the (writable) data dir, so it needs no
        # separate bind mount here.
        sandbox_prefix += [
            f"--property=ReadWritePaths={p}"
            for p in [
                home / ".claude", home / ".claude.json",
                home / ".cache", home / ".npm",
                home / ".ssh", home / ".gitconfig",
            ]
            if p.exists()
        ]
        _skip_env = {"HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "PYTHONDONTWRITEBYTECODE"}
        for k, v in env.items():
            if k in _skip_env or "\n" in v:
                continue
            sandbox_prefix.append(f"--setenv={k}={v}")
        sandbox_prefix.append("--setenv=PYTHONDONTWRITEBYTECODE=1")
        gws_cache = home / ".cache" / "gws"
        if gws_cache.exists():
            sandbox_prefix.append(f"--setenv=GOOGLE_WORKSPACE_CLI_CONFIG_DIR={gws_cache}")
            sandbox_prefix.append("--setenv=GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file")
        sandbox_prefix.append("--")
        cmd = sandbox_prefix + cmd
        unit_name = resume_unit

    try:
        log_handle = open(log_file, "a")  # noqa: SIM115 - handle stays open for subprocess stdout
        log_handle.write(f"\n--- RESUME ATTEMPT {resume_attempt} at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
    except Exception:
        listener.logger.exception("Cannot open log for resume")
        return False

    chown_workspace(listener.config, workspace)

    # Remove stale markers from previous session
    for marker in (".clean_exit", ".last_sent_message_id"):
        (workspace / marker).unlink(missing_ok=True)

    # Rate-limit concurrent inits (same as spawn_session)
    init_timeout = listener.config.agent.session_init_timeout
    if not listener.init_semaphore.acquire(timeout=init_timeout):
        listener.logger.warning(
            "Init semaphore timeout (%ds) for resume #%s > %s",
            init_timeout, stream, topic,
        )
        log_handle.close()
        _notify_resume_init_timeout(
            listener,
            init_timeout,
            stream,
            topic,
            resume_attempt,
            session_trigger_type,
            session_trigger_ref,
        )
        return False

    try:
        process = subprocess.Popen(
            cmd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=str(workspace),
            env=env,
        )
    except Exception:
        listener.init_semaphore.release()
        log_handle.close()
        listener.logger.exception("Resume Popen failed")
        return False

    stop_event = threading.Event()
    with listener.sessions_lock:
        session_ref = listener.active_sessions.get(key)
        if session_ref:
            # Stop old poller thread before replacing stop_event
            old_stop = session_ref.stop_event
            if old_stop:
                old_stop.set()
            session_ref.process = process
            session_ref.log_file = log_file
            session_ref.log_handle = log_handle
            session_ref.unit_name = unit_name
            session_ref.stop_event = stop_event
            session_ref.resume_attempts = resume_attempt
            session_ref.init_semaphore_held = True

    listener.logger.info(
        "Resumed session: #%s > %s (PID %d, attempt %d)",
        stream, topic, process.pid, resume_attempt,
    )

    from lib.session_monitor import monitor_session
    threading.Thread(
        target=lambda: monitor_session(
            listener, key, process, workspace, stream, topic,
            log_file, trigger_message_id, unit_name,
        ),
        daemon=True,
        name=f"monitor-resume-{session_ref.session_id if session_ref else 'unknown'}",
    ).start()

    from lib.chat_helpers import poll_chat_messages
    if not stream.startswith("__"):
        threading.Thread(
            target=lambda: poll_chat_messages(
                listener.client, listener.bot_user_id, workspace,
                stream, topic, trigger_message_id, stop_event, listener.logger,
            ),
            daemon=True,
            name=f"chat-poller-resume-{session_ref.session_id if session_ref else 'unknown'}",
        ).start()

    return True


def snapshot_active_sessions(listener: ChatListener) -> Path | None:
    """Serialize active sessions to a state file for restart recovery."""
    state_file = PROJECT_ROOT / "data" / ".restart_recovery.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    sessions = []

    with listener.sessions_lock:
        for _key, session in listener.active_sessions.items():
            if session.process is None:
                continue
            sessions.append({
                "stream": session.stream,
                "topic": session.topic,
                "user_email": session.user_email or "",
                "workspace": str(session.workspace),
                "claude_session_id": session.claude_session_id or session.session_id,
                "session_id": session.session_id,
                "trigger_message_id": session.trigger_message_id,
                "started_at": session.started_at,
            })

    if not sessions:
        return None

    try:
        state_file.write_text(json.dumps(sessions, indent=2))
        return state_file
    except Exception:
        listener.logger.exception("Failed to write restart recovery state")
        return None


def recover_from_restart(listener: ChatListener) -> int:
    """Resume sessions that were active before a restart.

    Called on listener startup. Returns count of resumed sessions.
    """
    state_file = PROJECT_ROOT / "data" / ".restart_recovery.json"
    if not state_file.exists():
        return 0

    try:
        sessions = json.loads(state_file.read_text())
        state_file.unlink()
    except Exception:
        listener.logger.exception("Failed to read restart recovery state")
        try:
            state_file.unlink(missing_ok=True)
        except Exception:
            pass
        return 0

    resumed = 0
    for entry in sessions:
        workspace = Path(entry["workspace"])
        claude_sid = entry.get("claude_session_id", "")

        if not workspace.is_dir():
            continue
        if not claude_sid:
            continue

        stream = entry["stream"]
        topic = entry["topic"]
        key = listener._session_key(stream, topic)

        with listener.sessions_lock:
            if key in listener.active_sessions:
                continue
            sentinel = ActiveSession(
                stream=stream,
                topic=topic,
                process=None,
                workspace=workspace,
                started_at=time.time(),
                session_id=entry["session_id"],
                trigger_message_id=entry.get("trigger_message_id"),
                user_email=entry.get("user_email", ""),
            )
            listener.active_sessions[key] = sentinel

        try:
            log_file = workspace / f"resume_{time.strftime('%Y%m%d_%H%M%S')}.log"
            success = resume_session(
                listener, key, stream, topic, workspace, claude_sid,
                log_file, entry.get("trigger_message_id"), None, 1,
            )
            if success:
                resumed += 1
                if not stream.startswith("__"):
                    try:
                        listener.client.post(stream, topic, ":arrows_counterclockwise: Session resumed.")
                    except Exception:
                        pass
            else:
                with listener.sessions_lock:
                    listener.active_sessions.pop(key, None)
        except Exception:
            listener.logger.exception(
                "Restart recovery failed for #%s > %s", stream, topic
            )
            with listener.sessions_lock:
                listener.active_sessions.pop(key, None)

    return resumed
