"""Session spawning — extracted from ChatListener._spawn_session / _drain_queue.

Creates workspaces, builds CLI commands, and launches Claude Code subprocesses.
"""

from __future__ import annotations

import json
import os
import random
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from datetime import UTC
from datetime import datetime as _datetime
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console

from lib.chat_helpers import poll_chat_messages, resolve_user_name
from lib.config import PROJECT_ROOT, load_auth_with_email
from lib.models import ActiveSession, QueuedRequest
from lib.prompt_builder import (
    fetch_context_index,
    format_memory_block,
    inject_context_index,
    retrieve_and_format_memory,
)
from lib.security import wrap_external_content
from lib.session_monitor import monitor_session
from lib.workspace import chown_workspace, cleanup_workspace, create_workspace, generate_mcp_json

if TYPE_CHECKING:
    from lib.listener import ChatListener

console = Console()


def _strip_flag_with_value(parts: list[str], flag: str) -> list[str]:
    """Remove a CLI flag and its following value token from a shlex-quoted token list.

    Tokens may be shlex.quote'd, so compare on the unquoted form. Matches the
    two-token form (``--flag value``); our config always writes flags this way
    (see config/config.yaml), so the ``--flag=value`` form is not handled.
    """
    out: list[str] = []
    skip_next = False
    for part in parts:
        if skip_next:
            skip_next = False
            continue
        if part.strip("'\"") == flag:
            skip_next = True
            continue
        out.append(part)
    return out


def _writable_path_prop(path: Path) -> str:
    """Pick BindPaths (for paths under tmpfs) or ReadWritePaths (outside)."""
    try:
        path.relative_to(PROJECT_ROOT)
        return f"--property=BindPaths={path}"      # under tmpfs, need bind mount
    except ValueError:
        return f"--property=ReadWritePaths={path}"  # outside tmpfs, direct access


def _pre_inject_context(
    client, stream: str, topic: str, trigger_message_id: int,
    bot_name: str, time_prefix: str, logger,
) -> str | None:
    """Fetch recent messages and build a pre-injected startup prompt.

    Returns the rewritten startup prompt on success, or None on failure
    (caller should keep the original set_context()-based prompt).
    """
    try:
        messages = client.history(stream, topic, limit=20)
        if not messages:
            return None
        # Size-aware: drop oldest messages if formatted context is too large.
        # Threads with large messages can exceed 128KB, crashing the session
        # via MAX_ARG_STRLEN.  48KB keeps context useful without waste —
        # the agent can fetch more history.
        MAX_CONTEXT_BYTES = 48 * 1024
        from lib.chat import format_messages
        formatted = format_messages(messages, include_thread=False)
        while len(formatted.encode("utf-8")) > MAX_CONTEXT_BYTES and len(messages) > 1:
            messages = messages[1:]  # drop oldest
            formatted = format_messages(messages, include_thread=False)
        # If a single combined message still exceeds the cap (e.g. consecutive
        # messages merged by _combine_messages), hard-truncate the string.
        encoded = formatted.encode("utf-8")
        if len(encoded) > MAX_CONTEXT_BYTES:
            formatted = encoded[:MAX_CONTEXT_BYTES].decode("utf-8", errors="ignore").rsplit("\n", 1)[0]
        formatted = wrap_external_content(formatted, "chat_conversation_history")
        n = len(messages)
        context_block = (
            f"--- CONVERSATION HISTORY ({n} most recent messages, oldest first) ---\n"
            f"\n{formatted}"
            f"\n--- END CONVERSATION HISTORY ---"
        )
        return (
            time_prefix
            + f"You are {bot_name}. "
            + "Your session is already active (auto-initialized). "
            + "Add_reaction with thinking on the Trigger Message ID from your Session Identity. "
            + "Before diving into any work, post a quick ack showing you understood the request, "
            + "then follow the Workflow in your system prompt.\n\n"
            + context_block
        )
    except Exception:
        logger.debug("Pre-inject conversation context failed", exc_info=True)
        return None


def _notify_spawn_init_timeout(
    listener: ChatListener,
    timeout_seconds: int,
    stream: str,
    topic: str,
    trigger_type: str,
    trigger_ref: str,
    display_name: str = "",
) -> None:
    """Best-effort admin and channel notification for dropped spawn requests."""
    try:
        listener._send_admin_dm(
            f":warning: Session spawn init semaphore timeout\n"
            f"Timeout: {timeout_seconds}s\n"
            f"Stream/topic: #{stream} > {topic}\n"
            f"Trigger type: {trigger_type or '(none)'}\n"
            f"Trigger ref: {trigger_ref or '(none)'}"
        )
    except Exception:
        listener.logger.debug("Admin DM failed for init semaphore timeout", exc_info=True)
    if not stream.startswith("__"):
        label = (display_name or topic).replace("`", "'")
        try:
            listener.client.post(
                stream, topic, f":hourglass: `{label}` timed out before starting."
            )
        except Exception:
            listener.logger.debug("Stream timeout notice failed for #%s > %s", stream, topic, exc_info=True)


def _classify_session_type(stream: str, prompt_override: str, trigger_type: str) -> str:
    """Classify the session type for identity and timeout reporting."""
    if stream == "__scheduled__":
        return "scheduled_dm"
    if trigger_type == "transcript":
        return "transcript"
    if prompt_override:
        return "scheduled_stream"
    return "mention"


def spawn_session(
    listener: ChatListener,
    stream: str,
    topic: str,
    user_email: str,
    prompt_override: str = "",
    trigger_message_id: int | None = None,
    mention_email: str = "",
    skip_memory: bool = False,
    trigger_type: str = "",
    trigger_ref: str = "",
    display_name: str = "",
) -> None:
    """Create a workspace and launch a Claude Code subprocess.

    Args:
        listener: The ChatListener instance.
        stream: Channel name.
        topic: Thread name.
        user_email: Who triggered this session.
        prompt_override: If set, replaces the default startup prompt.
            Used by scheduled tasks to inject the task-specific prompt.
        trigger_message_id: Message ID that triggered this session.
        mention_email: Email to @-mention in results (scheduled tasks only).
        display_name: Human-facing label for timeout notices, usually a
            scheduled task display name.

    If the concurrency cap is reached, queues the request instead.
    """
    key = listener._session_key(stream, topic)

    # Atomic check — hold the lock through the active check, capacity check,
    # and sentinel insertion to prevent a TOCTOU race on the concurrency cap.
    queued_info: tuple[int, str, str] | None = None  # (pos, stream, topic) if queued
    already_active = False

    with listener.sessions_lock:
        # Already running?
        if key in listener.active_sessions:
            session = listener.active_sessions[key]
            if session.process is None or session.process.poll() is None:
                # Sentinel (process=None) or live process — already active
                already_active = True
            else:
                # Process is dead — remove stale entry
                if session.log_handle:
                    try:
                        session.log_handle.close()
                    except Exception:
                        pass
                del listener.active_sessions[key]

        if not already_active:
            # Concurrency cap
            active_count = listener._active_count_locked()
            if active_count >= listener.config.agent.max_concurrent_sessions:
                listener.queue.append(
                    QueuedRequest(
                        stream=stream,
                        topic=topic,
                        user_email=user_email,
                        queued_at=time.time(),
                        prompt_override=prompt_override,
                        trigger_message_id=trigger_message_id,
                        mention_email=mention_email,
                        skip_memory=skip_memory,
                        trigger_type=trigger_type,
                        trigger_ref=trigger_ref,
                        display_name=display_name,
                    )
                )
                queued_info = (len(listener.queue), stream, topic)
            else:
                # Reserve the slot with a sentinel (prevents other threads from
                # exceeding the cap while we set up workspace/subprocess outside the lock).
                _session_id = str(uuid.uuid4())
                # Ensure no collision with active sessions (statistically
                # near-impossible with uuid4, but costs nothing to check).
                _existing_ids = {
                    s.session_id
                    for s in listener.active_sessions.values()
                }
                while _session_id in _existing_ids:
                    _session_id = str(uuid.uuid4())
                sentinel = ActiveSession(
                    stream=stream,
                    topic=topic,
                    process=None,
                    workspace=Path("/dev/null"),  # placeholder
                    started_at=time.time(),
                    session_id=_session_id,
                    trigger_message_id=trigger_message_id,
                    trigger_type=trigger_type,
                    trigger_ref=trigger_ref,
                )
                listener.active_sessions[key] = sentinel

    # ── Chat reactions (outside lock — no blocking I/O under sessions_lock) ──
    if already_active:
        console.print(f"[yellow]Session already active:[/yellow] #{stream} > {topic}")
        if trigger_message_id:
            listener._react_to_message(trigger_message_id, random.choice(["hourglass", "hourglass"]))
        return

    if trigger_message_id:
        listener._react_to_message(trigger_message_id, "eyes")

    if queued_info:
        queue_pos, q_stream, q_topic = queued_info
        console.print(f"[yellow]Queued:[/yellow] #{q_stream} > {q_topic} (position {queue_pos})")
        return

    # ── Per-user OAuth token (before workspace to bail early) ──
    # Reload each session so edits take effect without restart.
    oauth_email, token = load_auth_with_email()  # TODO: load_auth_with_email(user_email) for per-user lookup
    if not token:
        console.print(f"[red]All OAuth tokens rate-limited:[/red] #{stream} > {topic}")
        if not stream.startswith("__"):
            try:
                listener.client.post(
                    stream, topic, ":warning: All OAuth tokens rate-limited."
                )
            except Exception:
                pass
        with listener.sessions_lock:
            listener.active_sessions.pop(key, None)
        drain_queue(listener)
        return

    # ── Init semaphore — rate-limit concurrent session boots ────
    # Prevents CPU contention from N simultaneous claude+MCP inits
    # that causes MCP tool registration failures.  Blocks until a
    # permit is available (or timeout).  Sentinel already holds our
    # alive slot; this only gates the Popen.
    init_timeout = listener.config.agent.session_init_timeout
    if not listener.init_semaphore.acquire(timeout=init_timeout):
        listener.logger.warning(
            "Init semaphore timeout (%ds) for #%s > %s — bailing",
            init_timeout, stream, topic,
        )
        timeout_trigger_type = trigger_type or _classify_session_type(
            stream, prompt_override, trigger_type
        )
        timeout_trigger_ref = trigger_ref or (
            str(trigger_message_id) if trigger_message_id is not None else ""
        )
        with listener.sessions_lock:
            listener.active_sessions.pop(key, None)
        _notify_spawn_init_timeout(
            listener,
            init_timeout,
            stream,
            topic,
            timeout_trigger_type,
            timeout_trigger_ref,
            display_name=display_name,
        )
        drain_queue(listener)
        return

    # Check for shutdown while we were waiting on the semaphore
    if listener.shutting_down.is_set():
        listener.init_semaphore.release()
        with listener.sessions_lock:
            listener.active_sessions.pop(key, None)
        return

    # ── Workspace setup + spawn (outside lock) ─────────────────
    # Wrapped in try/except so the sentinel is always cleaned up if
    # anything fails (disk full, permission error, Popen failure, etc.).
    workspace = None
    try:
        workspace = create_workspace(listener.config, stream, topic, user_email, session_id=_session_id)
        mcp_json_path = generate_mcp_json(
            listener.config, workspace,
            trigger_message_id=trigger_message_id,
            session_id=_session_id,
            stream=stream,
            topic=topic,
        )

        # Classify session type for identity block and hooks
        _session_type = _classify_session_type(stream, prompt_override, trigger_type)

        # Derive trigger_type from session_type if not explicitly provided
        if not trigger_type:
            trigger_type = _session_type
        if not trigger_ref and trigger_message_id is not None:
            trigger_ref = str(trigger_message_id)

        # Write session metadata (trigger_message_id + session_type + dashboard URL)
        meta_path = workspace / "metadata.json"
        meta = json.loads(meta_path.read_text())
        meta["session_type"] = _session_type
        if trigger_message_id is not None:
            meta["trigger_message_id"] = trigger_message_id
        dash_url = listener.config.agent.dashboard_base_url
        if dash_url:
            meta["dashboard_url"] = dash_url.rstrip("/")
        meta_path.write_text(json.dumps(meta, indent=2))

        # ── Prompts ───────────────────────────────────────────────
        # Escape channel/thread to prevent prompt injection from
        # user-controlled thread names.
        safe_stream = stream.replace("'", "\\'").replace("\n", " ").replace("\r", " ").replace("\0", "")
        safe_topic = topic.replace("'", "\\'").replace("\n", " ").replace("\r", " ").replace("\0", "")
        safe_email = user_email.replace("\n", " ").replace("\r", " ").replace("\0", "")

        # Inject current time into startup prompt (config timezone or UTC)
        # Use locale-independent day names (strftime %A delegates to C library locale)
        _DAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
        tz_name = listener.config.agent.timezone
        try:
            from zoneinfo import ZoneInfo
            _now = _datetime.now(ZoneInfo(tz_name)) if tz_name else _datetime.now(UTC)
            time_str = f"{_DAYS[_now.weekday()]}, {_now.strftime('%Y-%m-%d %H:%M %Z')}"
        except (ImportError, KeyError):
            _now_utc = _datetime.now(UTC)
            time_str = f"{_DAYS[_now_utc.weekday()]}, {_now_utc.strftime('%Y-%m-%d %H:%M UTC')}"
        time_prefix = f"Current time: {time_str}. "

        if stream == "__scheduled__":
            # DM scheduled tasks: prompt_override is already wrapped by the
            # caller (_execute_scheduled_task) — pass through as-is.
            startup_prompt = time_prefix + prompt_override
        elif trigger_type == "transcript":
            # Transcript sessions: prompt is already fully built by
            # transcript_poller._build_prompt() with proper wrapping.
            # The chat MCP server's auto-init handles session activation via
            # SESSION_CHANNEL/SESSION_THREAD env vars.
            startup_prompt = (
                time_prefix
                + "Your session is already active (auto-initialized). "
                + "Before doing any analysis, post a brief reply() acknowledging the transcript and what you plan to do. "
                + "Then follow the Workflow in your system prompt.\n\n"
                + prompt_override
            )
        elif prompt_override:
            wrapped_prompt = wrap_external_content(prompt_override, "scheduled_task_prompt")
            # Resolve @-mention target (only for valid emails)
            mention_line = ""
            if mention_email and "@" in mention_email:
                mention_name = resolve_user_name(listener.client, mention_email, listener._user_name_cache, listener.logger)
                mention_line = f"Mention @**{mention_name}** when posting results. "
            startup_prompt = (
                time_prefix
                + "This is a scheduled task, not a user conversation. "
                + mention_line
                + f"Call set_context('{safe_stream}', '{safe_topic}', num_messages=5), "
                + 'execute the task, post results with reply(), then call end_session(""). '
                + f"Task:\n{wrapped_prompt}"
            )
        else:
            # Default: full set_context (overridden below if context pre-injection succeeds)
            startup_prompt = (
                time_prefix
                + f"You are {listener.bot_name}. "
                + f"Call set_context('{safe_stream}', '{safe_topic}') to join the conversation, "
                + "then add_reaction with thinking on the trigger message ID from set_context's response. "
                + "Before diving into any work, post a quick ack showing you understood the request, then follow the Workflow in your system prompt."
            )

        # ── Write multiline args to files ────────────────────────
        # systemd-run --pipe serialises the ExecStart= command into
        # a transient .service INI file.  Any newlines in CLI args
        # corrupt the INI (lines become bogus section headers).
        # Write prompts to files; the wrapper script reads them back.
        prompt_file = workspace / ".prompt"

        sys_prompt_file = None
        if listener._system_prompt:
            sys_prompt_file = workspace / ".system_prompt"
            prompt_text = listener._system_prompt
            index_content = fetch_context_index(listener.logger, listener.config.agent.index_url, listener.config.memory_path)
            if index_content:
                prompt_text = inject_context_index(prompt_text, index_content)
            else:
                # Don't leave the literal {the_index} placeholder in the prompt
                prompt_text = prompt_text.replace("{the_index}", "")

            # ── Session identity (survives compaction via system prompt) ──
            identity_block = (
                "\n\n## Session Identity\n"
                f"Stream: {safe_stream}\n"
                f"Topic: {safe_topic}\n"
                f"Session ID: {_session_id}\n"
                f"Type: {_session_type}\n"
                f"Requester: {safe_email}\n"
            )
            if trigger_message_id is not None:
                identity_block += f"Trigger Message ID: {trigger_message_id}\n"
            if _session_type == "scheduled_dm":
                _dm_target = safe_topic.removeprefix("dm-") if safe_topic.startswith("dm-") else ""
                if _dm_target:
                    identity_block += f"DM Target: {_dm_target}\n"
            prompt_text += identity_block

            sys_prompt_file.write_text(prompt_text)

        # ── Retrieve auto-recalled memory (injected into initial user turn, below) ──
        # Memory lives in the user turn rather than the system prompt so:
        #   (1) it doesn't own the last-10% attention slot of the system prompt
        #   (2) the current conversation (end of user turn) gets end-of-turn attention,
        #       not memory entries
        #   (3) system prompt stays cache-stable across sessions with varying memory
        memory_block = ""
        try:
            if listener.config.memory.auto_inject:
                memory_content = retrieve_and_format_memory(
                    listener.config.memory_path,
                    stream=stream,
                    topic=topic,
                    user_email=user_email,
                    prompt_override=prompt_override,
                    threshold=listener.config.memory.injection_threshold,
                    max_entries=listener.config.memory.injection_max_entries,
                )
                if memory_content:
                    memory_block = format_memory_block(memory_content) + "\n\n"
        except Exception:
            pass  # Graceful degradation — no injection = no memory block

        # ── Pre-inject conversation context (mention sessions only) ──
        # On success, startup prompt skips set_context() — the chat MCP server's
        # auto-init handles activation via SESSION_CHANNEL/SESSION_THREAD env vars.
        # On failure, keeps original startup_prompt with set_context().
        if trigger_message_id is not None and _session_type == "mention":
            injected = _pre_inject_context(
                listener.client, stream, topic, trigger_message_id,
                listener.bot_name, time_prefix, listener.logger,
            )
            if injected:
                startup_prompt = injected

        # Prepend auto-recalled memory to the initial user turn.
        # Order within the turn: <agent_memory> → conversation history → trigger/startup.
        # Memory at the top, current conversation at the end (where attention peaks).
        if memory_block:
            startup_prompt = memory_block + startup_prompt

        prompt_file.write_text(startup_prompt)

        # ── Build CLI command ─────────────────────────────────────
        # Wrap in bash -c so systemd ExecStart= is a single line.
        # File-based flags avoid $(cat ...) expansion that can exceed
        # Linux MAX_ARG_STRLEN (128KB) for threads with large messages.
        claude_bin = shutil.which(listener.config.claude.command) or shutil.which("claude") or listener.config.claude.command
        inner_parts = [shlex.quote(claude_bin)]
        for flag in listener.config.claude.flags:
            inner_parts.append(shlex.quote(flag))
        inner_parts.extend(["--mcp-config", shlex.quote(str(mcp_json_path))])
        # Load project settings only.  The workspace .claude/settings.json
        # is a merge of the project-level config (permissions, plugins,
        # agents, skills, commands) with session-specific hooks
        # (guard_ssh, chat_poll, end_session_guard).  User scope is not needed —
        # everything is self-contained in the project.
        inner_parts.extend(["--setting-sources", "'project'"])
        if sys_prompt_file:
            inner_parts.extend([
                "--append-system-prompt-file",
                shlex.quote(str(sys_prompt_file)),
            ])
        inner_parts.extend(["--session-id", shlex.quote(_session_id)])
        inner_parts.extend(["-p", f'< {shlex.quote(str(prompt_file))}'])
        cmd: list[str] = ["bash", "-c", " ".join(inner_parts)]

        # ── Environment ───────────────────────────────────────────
        env = os.environ.copy()
        # Prepend workspace .venv/bin so the writable per-session venv
        # shadows the read-only project .venv in PATH.  The agent can
        # then `uv add matplotlib` and `python3` resolves to the
        # workspace interpreter.  Falls back to the project .venv if
        # the workspace venv doesn't exist (e.g. creation failed).
        ws_venv_bin = workspace / ".venv" / "bin"
        if ws_venv_bin.is_dir():
            env["PATH"] = f"{ws_venv_bin}:{env.get('PATH', '')}"
        env["WORKSPACE_PATH"] = str(workspace)
        env["SESSION_USER_EMAIL"] = user_email
        env["CHAT_STORE_PATH"] = str(listener.config.chat_store_path)
        # Git reads ~/.gitconfig normally — sandbox exempts it via
        # ReadWritePaths.  No need for GIT_CONFIG_GLOBAL override.
        env["BOT_USER_ID"] = str(listener.bot_user_id)
        env["SESSION_ID"] = _session_id
        if trigger_message_id is not None:
            env["TRIGGER_MESSAGE_ID"] = str(trigger_message_id)
        for k, v in listener.config.claude.env.items():
            env[k] = v

        # ── A/B model selection ──────────────────────────────────
        selected_model = listener.config.claude.select_model()
        if selected_model:
            env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = selected_model
            # 4.7+ rejects manual extended thinking (budget_tokens) with a 400;
            # only 4.6 accepts --max-thinking-tokens. Strip it for non-4.6 models
            # (4.8 uses adaptive thinking via effort, which is the default).
            if "opus-4-6" not in selected_model:
                inner_parts = _strip_flag_with_value(inner_parts, "--max-thinking-tokens")
                cmd = ["bash", "-c", " ".join(inner_parts)]
        # Record the model we *requested* at spawn — the A/B arm if set, else the
        # configured default. This is the ground truth for which arm a session ran;
        # never re-derive it from the log echo, which is inconsistent (Claude Code
        # reports e.g. "claude-opus-4-6[1m][1m]" or a resolved dated id). Strip the
        # [1m] context-window flag so A/B grouping is clean (opus-4-8 vs opus-4-6).
        effective_model = (
            selected_model or env.get("ANTHROPIC_DEFAULT_OPUS_MODEL", "")
        ).replace("[1m]", "")

        if listener.config.agent.timezone:
            env["DISPLAY_TIMEZONE"] = listener.config.agent.timezone
        if skip_memory:
            env["SKIP_MEMORY_WRITE"] = "true"

        # ── Per-user OAuth token (loaded above, before workspace creation) ──
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token

        # ── Sandbox (systemd-run --pipe, Linux only) ─────────────
        #
        # Uses transient service (--pipe) instead of --scope so that
        # systemd security properties work.  --pipe bridges stdio to
        # Popen but does NOT inherit the parent environment, so every
        # env var is forwarded explicitly via --setenv.
        unit_name = f"claude-session-{_session_id}" if listener.config.sandbox_enabled else None
        if listener.config.sandbox_enabled:
            home = listener.config.sandbox_user_home
            sandbox_prefix = [
                "systemd-run", "--pipe",
                f"--uid={listener.config.sandbox.user}",
                f"--unit={unit_name}",
                f"--working-directory={workspace}",
                # Filesystem: OS + home read-only
                "--property=ProtectSystem=strict",
                "--property=ProtectHome=read-only",
                "--property=NoNewPrivileges=yes",
                "--property=PrivateTmp=yes",
                # ── PROJECT_ROOT isolation ──
                # Hide everything under PROJECT_ROOT behind a read-only tmpfs,
                # then bind-mount back only what MCP servers need to run.
                f"--property=TemporaryFileSystem={PROJECT_ROOT}:ro",
                f"--property=BindReadOnlyPaths={PROJECT_ROOT / 'lib'}",
                f"--property=BindReadOnlyPaths={PROJECT_ROOT / 'tools'}",
                f"--property=BindReadOnlyPaths={PROJECT_ROOT / '.venv'}",
                f"--property=BindReadOnlyPaths={PROJECT_ROOT / 'pyproject.toml'}",
                f"--property=BindReadOnlyPaths={PROJECT_ROOT / 'uv.lock'}",
                f"--property=BindReadOnlyPaths={PROJECT_ROOT / '.python-version'}",
                # The chat store lives under the data dir (writable below), so it
                # needs no separate read-only bind here.
                # ── Writable paths ──
                # Uses BindPaths for paths under tmpfs (PROJECT_ROOT), or
                # ReadWritePaths for paths outside (e.g. /srv/agent/data).
                _writable_path_prop(listener.config.memory_path),
                _writable_path_prop(workspace),
                # ── Home directories (outside PROJECT_ROOT) ──
                # These are under the sandbox user's home, governed by
                # ProtectHome=read-only.  ReadWritePaths can override
                # ProtectHome (real fs, not tmpfs).  Symlinks into the listener
                # user's home (plugins, etc.) stay read-only because
                # ProtectSystem=strict covers the listener's home.
                # Only include paths that exist — systemd fails with
                # 226/NAMESPACE if a ReadWritePaths target is missing.
            ] + [
                f"--property=ReadWritePaths={p}"
                for p in [
                    home / ".claude",
                    home / ".claude.json",
                    home / ".cache",
                    home / ".npm",
                    home / ".ssh",
                    home / ".gitconfig",
                ]
                if p.exists()
            ]
            # Forward env vars that MCP servers need (API keys, etc.)
            # but NEVER forward HOME — setting HOME=/root when running
            # as uid=<sandbox_user> causes claude to silently exit (HOME/UID
            # mismatch detection).  Systemd sets HOME from /etc/passwd,
            # which is correct.
            _skip_env = {"HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "PYTHONDONTWRITEBYTECODE"}
            for k, v in env.items():
                if k in _skip_env:
                    continue
                if "\n" in v:
                    continue
                sandbox_prefix.append(f"--setenv={k}={v}")
            sandbox_prefix.append("--setenv=PYTHONDONTWRITEBYTECODE=1")  # no __pycache__ in sandbox
            # workspace CLI: redirect runtime state to .cache (writable), skip OS keyring
            gws_cache = home / ".cache" / "gws"
            if gws_cache.exists():
                sandbox_prefix.append(f"--setenv=GOOGLE_WORKSPACE_CLI_CONFIG_DIR={gws_cache}")
                sandbox_prefix.append("--setenv=GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND=file")
            sandbox_prefix.append("--")
            cmd = sandbox_prefix + cmd

        # ── Log file ──────────────────────────────────────────────
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        log_file = listener.log_dir / f"session_{timestamp}_{_session_id}.log"

        # ── Chown workspace to sandbox user ──────────────────────
        chown_workspace(listener.config, workspace)

        # ── Spawn ─────────────────────────────────────────────────
        log_handle = open(log_file, "w")  # noqa: SIM115
        process = subprocess.Popen(
            cmd,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=str(workspace),
            env=env,
        )

        stop_event = threading.Event()
        session = ActiveSession(
            stream=stream,
            topic=topic,
            process=process,
            workspace=workspace,
            started_at=time.time(),
            session_id=_session_id,
            claude_session_id=_session_id,
            log_file=log_file,
            log_handle=log_handle,
            trigger_message_id=trigger_message_id,
            user_email=user_email,
            unit_name=unit_name,
            stop_event=stop_event,
            oauth_email=oauth_email,
            trigger_type=trigger_type,
            trigger_ref=trigger_ref,
            init_semaphore_held=True,
            model=effective_model,
        )

        # Replace sentinel with real session
        with listener.sessions_lock:
            listener.active_sessions[key] = session

        console.print(
            f"[green]Started session:[/green] #{stream} > {topic} "
            f"(PID {process.pid})"
        )
        listener.logger.info(
            "Session started: #%s > %s (PID %d)", stream, topic, process.pid
        )

        # Monitor in background
        threading.Thread(
            target=lambda: monitor_session(listener, key, process, workspace, stream, topic, log_file, trigger_message_id, unit_name),
            daemon=True,
            name=f"monitor-{_session_id}",
        ).start()

        # Background chat poller (skip for synthetic channels like __scheduled__)
        if not stream.startswith("__"):
            threading.Thread(
                target=lambda: poll_chat_messages(listener.client, listener.bot_user_id, workspace, stream, topic, trigger_message_id, stop_event, listener.logger),
                daemon=True,
                name=f"chat-poller-{_session_id}",
            ).start()

    except Exception as exc:
        console.print(f"[red]Error spawning session:[/red] {exc}")
        # Close log handle if it was opened
        try:
            log_handle.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass
        # Release init semaphore (acquired before the try block —
        # this except can only be reached after successful acquire).
        listener.init_semaphore.release()
        # Remove sentinel on failure
        with listener.sessions_lock:
            listener.active_sessions.pop(key, None)
        # Best-effort cleanup of the workspace we just created
        if workspace:
            cleanup_workspace(workspace)
        drain_queue(listener)


def drain_queue(listener: ChatListener) -> None:
    """If the queue is non-empty and we have capacity, spawn the next request.

    The entire check-and-pop is done under sessions_lock to prevent a
    race between concurrent monitor threads.
    """
    with listener.sessions_lock:
        if not listener.queue:
            return
        active_count = listener._active_count_locked()
        if active_count >= listener.config.agent.max_concurrent_sessions:
            return
        request = listener.queue.popleft()

    console.print(
        f"[cyan]Dequeued:[/cyan] #{request.stream} > {request.topic} "
        f"(waited {int(time.time() - request.queued_at)}s)"
    )
    # Pass prompt_override and trigger_message_id from the queued request
    spawn_session(
        listener, request.stream, request.topic, request.user_email,
        prompt_override=request.prompt_override,
        trigger_message_id=request.trigger_message_id,
        mention_email=request.mention_email,
        skip_memory=request.skip_memory,
        trigger_type=request.trigger_type,
        trigger_ref=request.trigger_ref,
        display_name=request.display_name,
    )
