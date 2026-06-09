"""Workspace manager.

Creates isolated per-session directories, generates MCP config,
and cleans up stale workspaces from prior crashes.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from lib.config import PROJECT_ROOT, Config

logger = logging.getLogger(__name__)


def create_workspace(
    config: Config, stream: str, topic: str, user_email: str,
    session_id: str,
) -> Path:
    """Create a fresh workspace directory with metadata.

    Args:
        session_id: Unified session ID used as the folder name.
    """
    folder_name = session_id
    workspace = config.workspaces_path / folder_name
    workspace.mkdir(parents=True, exist_ok=True)

    # Empty .git dir makes Claude Code treat the workspace as a project root,
    # so --setting-sources 'project' loads workspace/.claude/ settings.
    (workspace / ".git").mkdir(exist_ok=True)

    # Copy agents, skills, and commands from the project so headless
    # sessions can access them.  Copies (not symlinks) so that Claude Code
    # can't resolve the link back to PROJECT_ROOT and browse the source tree.
    claude_dir = workspace / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    for subdir in ("agents", "skills", "commands"):
        src = PROJECT_ROOT / ".claude" / subdir
        dst = claude_dir / subdir
        if src.is_dir() and not dst.exists():
            shutil.copytree(src, dst)

    _create_workspace_venv(workspace)

    metadata = {
        "session_id": folder_name,
        "stream": stream,
        "topic": topic,
        "user_email": user_email,
        "created_at": datetime.now(UTC).isoformat(),
    }
    (workspace / "metadata.json").write_text(json.dumps(metadata, indent=2))
    return workspace


def _create_workspace_venv(workspace: Path) -> None:
    """Create a lightweight Python project in the workspace for ad-hoc installs.

    Scaffolds a minimal ``pyproject.toml`` and runs ``uv sync`` so the agent
    can install packages with ``uv add matplotlib`` (the native uv workflow).
    The shell project ``.venv`` is bind-mounted read-only; this workspace
    venv shadows it in PATH (see ``session_spawn.py``).

    On failure the session falls back to the project ``.venv`` (read-only,
    same as before this change).
    """
    pyproject = workspace / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "workspace"\nversion = "0.0.0"\n'
        'requires-python = ">=3.12"\n'
    )
    try:
        result = subprocess.run(
            ["uv", "sync", "--quiet"],
            cwd=workspace,
            timeout=10,
            capture_output=True,
        )
        if result.returncode != 0:
            logger.warning(
                "uv sync failed (rc=%d): %s",
                result.returncode, result.stderr[:200],
            )
            # Clean up partial venv so PATH doesn't pick up a broken interpreter.
            shutil.rmtree(workspace / ".venv", ignore_errors=True)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.warning("workspace venv creation failed: %s", exc)
        shutil.rmtree(workspace / ".venv", ignore_errors=True)


def chown_workspace(config: Config, workspace: Path) -> None:
    """Chown entire workspace tree to the sandbox user.

    Call this after ALL files have been written (prompts, hooks, mcp.json)
    but before launching the session process.
    """
    if not config.sandbox_enabled:
        return
    import pwd
    try:
        pw = pwd.getpwnam(config.sandbox.user)
        for dirpath, _dirs, files in os.walk(workspace):
            os.chown(dirpath, pw.pw_uid, pw.pw_gid)
            for name in files:
                os.chown(os.path.join(dirpath, name), pw.pw_uid, pw.pw_gid)
    except (KeyError, OSError):
        pass  # best-effort


def cleanup_workspace(workspace_path: Path) -> None:
    """Remove a workspace directory and all its contents."""
    shutil.rmtree(workspace_path, ignore_errors=True)


def _load_project_mcp_servers() -> dict:
    """Load MCP server definitions from the project ``.mcp.json``.

    Returns the ``mcpServers`` dict (may be empty).  Commands are
    rewritten so they run from ``PROJECT_ROOT`` — the workspace copies
    these entries verbatim, so relative paths must be made absolute.
    """
    mcp_json = PROJECT_ROOT / ".mcp.json"
    if not mcp_json.exists():
        return {}
    try:
        data = json.loads(mcp_json.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    servers = data.get("mcpServers", {})
    from lib.npm_cache import ensure_fresh, resolve_npx_to_global

    # Trigger background update if global packages are stale (>24h).
    ensure_fresh(max_age_hours=24)

    for name, cfg in servers.items():
        if cfg.get("command") == "bash" and cfg.get("args"):
            # Rewrite bash commands so they resolve from PROJECT_ROOT.
            inner_cmd = cfg["args"][-1]
            if not inner_cmd.startswith("cd "):
                cfg["args"][-1] = f'cd "{PROJECT_ROOT}" && {inner_cmd}'
        elif cfg.get("command") == "npx":
            # Resolve npx to pre-installed global binary if available.
            servers[name] = resolve_npx_to_global(cfg)
    return servers


def generate_mcp_json(
    config: Config,
    workspace_path: Path,
    trigger_message_id: int | None = None,
    session_id: str = "",
    stream: str = "",
    topic: str = "",
) -> Path:
    """Write mcp.json into the workspace.

    Three servers are produced:
    - ``maestro`` — memory + scheduling (session-specific env vars)
    - ``chat`` — chat tools (session-specific, overrides .mcp.json default)
    - ``app`` — task tools (from project .mcp.json, cd-rewritten)

    Project-level servers from ``.mcp.json`` are loaded first, then
    session-specific entries override them so headless sessions get
    full env vars (WORKSPACE_PATH, TRIGGER_MESSAGE_ID, etc.).

    TODO: Once this project is pip-installable, switch from
    ``bash -c "cd ... && uv run"`` to ``uvx shell-mcp`` so
    the MCP server can launch from anywhere without referencing PROJECT_ROOT.
    """
    # Start with project-level servers (.mcp.json) — app defaults
    servers = _load_project_mcp_servers()

    # Session-specific: maestro (memory + scheduling)
    wb_env = {
        "MEMORY_BASE_PATH": str(config.memory_path),
        "SCHEDULER_DB_PATH": str(config.scheduler_db_path),
        "CHAT_STORE_PATH": str(config.chat_store_path),
        "CHAT_BOT_NAME": config.name,
    }
    if config.agent.timezone:
        wb_env["DISPLAY_TIMEZONE"] = config.agent.timezone
    openai_key = os.environ.get("OPENAI_API_KEY", "")
    if openai_key:
        wb_env["OPENAI_API_KEY"] = openai_key
    servers["maestro"] = {
        "command": "bash",
        "args": [
            "-c",
            f'cd "{PROJECT_ROOT}" && uv run python -m lib.mcp_server',
        ],
        "env": wb_env,
    }

    # Session-specific: chat (agent-facing chat tools, per-session context)
    chat_env = {
        "CHAT_STORE_PATH": str(config.chat_store_path),
        "CHAT_BOT_NAME": config.name,
        "WORKSPACE_PATH": str(workspace_path),
    }
    if trigger_message_id is not None:
        chat_env["TRIGGER_MESSAGE_ID"] = str(trigger_message_id)
    if session_id:
        chat_env["SESSION_ID"] = session_id
    if stream and stream != "__scheduled__":
        chat_env["SESSION_CHANNEL"] = stream
        if topic:
            chat_env["SESSION_THREAD"] = topic
    dashboard_url = config.agent.dashboard_base_url
    if dashboard_url:
        chat_env["DASHBOARD_BASE_URL"] = dashboard_url
    servers["chat"] = {
        "command": "bash",
        "args": [
            "-c",
            f'cd "{PROJECT_ROOT}" && uv run python -m lib.start_chat_mcp',
        ],
        "env": chat_env,
    }

    mcp_config = {"mcpServers": servers}
    mcp_json_path = workspace_path / "mcp.json"
    mcp_json_path.write_text(json.dumps(mcp_config, indent=2))

    # Also generate hook settings for async chat polling
    generate_hook_settings(config, workspace_path)

    return mcp_json_path


def generate_hook_settings(config: Config, workspace_path: Path) -> Path:
    """Write .claude/settings.json merging project config with session hooks.

    Starts from the project-level ``.claude/settings.json`` (permissions,
    plugins, skill-activation hooks, etc.) and adds session-specific hooks:

    - **PreToolUse**: SSH key guard — blocks tool calls that would expose
      private keys.  Pure regex, no I/O.
    - **PostToolUse**: chat polling — reads pre-formatted JSON from
      the listener's background poller thread.

    The workspace ``.git`` marker makes Claude Code treat the workspace as
    the project root, so this merged file *is* the project scope for
    headless sessions.
    """
    # Load project-level settings as the base
    project_settings_path = PROJECT_ROOT / ".claude" / "settings.json"
    if project_settings_path.exists():
        try:
            settings = json.loads(project_settings_path.read_text())
        except (json.JSONDecodeError, OSError):
            settings = {}
    else:
        settings = {}

    # Copy hook scripts into the workspace so hook commands don't reference
    # PROJECT_ROOT paths.  Uses $CLAUDE_PROJECT_DIR (set by Claude Code to the
    # project root where .git/ is) which stays constant even when cwd changes.
    hooks_dst = workspace_path / ".hooks"
    hooks_dst.mkdir(exist_ok=True)
    for script in ("guard_ssh.py", "guard_github.py", "guard_env_dump.py",
                    "chat_poll.sh", "end_session_guard.py",
                    "compact_context.sh", "compact_notify.py"):
        src = PROJECT_ROOT / "hooks" / script
        dst = hooks_dst / script
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)

    # Drop UserPromptSubmit hooks — headless --pipe sessions have no
    # subsequent user turns, so these never fire.
    settings.get("hooks", {}).pop("UserPromptSubmit", None)

    # Append session-specific hooks — preserves any project-level
    # PreToolUse/PostToolUse hooks from settings.json.
    # Hook commands use $CLAUDE_PROJECT_DIR to reference workspace-local copies
    # instead of absolute PROJECT_ROOT paths (which are hidden by tmpfs).
    #
    # Security hooks use the project .venv python (read-only bind-mount)
    # rather than bare ``python3`` to prevent the workspace venv from
    # shadowing the interpreter.  An agent could ``uv add`` a package
    # that ships a stdlib-named module (json.py, os.py), poisoning hooks
    # that import stdlib.  The project .venv python is immutable.
    project_python = str(PROJECT_ROOT / ".venv" / "bin" / "python3")
    hooks = settings.setdefault("hooks", {})
    hooks.setdefault("PreToolUse", []).extend([
        {
            "matcher": "",
            "hooks": [
                {
                    "type": "command",
                    "command": f'{project_python} "$CLAUDE_PROJECT_DIR/.hooks/guard_ssh.py"',
                    "timeout": 5,
                }
            ],
        },
        {
            "matcher": "Bash",
            "hooks": [
                {
                    "type": "command",
                    "command": f'{project_python} "$CLAUDE_PROJECT_DIR/.hooks/guard_github.py"',
                    "timeout": 5,
                },
                {
                    "type": "command",
                    "command": f'{project_python} "$CLAUDE_PROJECT_DIR/.hooks/guard_env_dump.py"',
                    "timeout": 5,
                },
            ],
        },
        {
            # guard_env_dump also runs on Read so the proc-environ path
            # can't be bypassed by routing around Bash.
            "matcher": "Read",
            "hooks": [
                {
                    "type": "command",
                    "command": f'{project_python} "$CLAUDE_PROJECT_DIR/.hooks/guard_env_dump.py"',
                    "timeout": 5,
                },
            ],
        },
        {
            "matcher": "mcp__chat__(end_session|sign_off)",
            "hooks": [
                {
                    "type": "command",
                    "command": f'{project_python} "$CLAUDE_PROJECT_DIR/.hooks/end_session_guard.py"',
                    "timeout": 5,
                }
            ],
        },
    ])
    hooks.setdefault("PostToolUse", []).append(
        {
            "matcher": "",
            "hooks": [
                {
                    "type": "command",
                    "command": 'bash "$CLAUDE_PROJECT_DIR/.hooks/chat_poll.sh"',
                    "timeout": 5,
                }
            ],
        }
    )

    # SessionStart hooks — inject set_context() instruction on initial
    # start and after context compaction (recovery from summarization).
    # Use specific matchers to avoid double-fire ("" matches everything).
    hooks.setdefault("SessionStart", []).extend([
        {
            "matcher": "startup",
            "hooks": [{
                "type": "command",
                "command": 'bash "$CLAUDE_PROJECT_DIR/.hooks/compact_context.sh"',
                "timeout": 5,
            }],
        },
        {
            "matcher": "compact",
            "hooks": [{
                "type": "command",
                "command": 'bash "$CLAUDE_PROJECT_DIR/.hooks/compact_context.sh"',
                "timeout": 5,
            }],
        },
    ])

    # PreCompact hook — post a status message to chat when compaction starts.
    hooks.setdefault("PreCompact", []).append({
        "matcher": "",
        "hooks": [{
            "type": "command",
            "command": f'{project_python} "$CLAUDE_PROJECT_DIR/.hooks/compact_notify.py"',
            "timeout": 10,
        }],
    })

    # Deny Write/Edit on shared DBs — reads are fine (useful for debugging),
    # but writes via Claude Code tools could corrupt shared SQLite state.
    # MCP servers use direct Python I/O, unaffected by tool-level deny rules.
    permissions = settings.setdefault("permissions", {})
    deny_list = permissions.setdefault("deny", [])
    data_path = str(config.memory_path)
    deny_list.extend([
        f"Write(//{data_path}/schedules.db*)",
        f"Write(//{data_path}/session_history.db*)",
        f"Write(//{data_path}/memory_index.db*)",
        f"Edit(//{data_path}/schedules.db*)",
        f"Edit(//{data_path}/session_history.db*)",
        f"Edit(//{data_path}/memory_index.db*)",
    ])

    claude_dir = workspace_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(json.dumps(settings, indent=2))
    # Read-only so the agent can't remove guards mid-session.
    # Claude Code writes permission grants to settings.local.json, not here.
    settings_path.chmod(0o444)
    return settings_path


def cleanup_stale_workspaces(
    config: Config,
    max_age_hours: int | None = None,
    exclude: list[Path] | None = None,
) -> int:
    """Remove workspace directories older than max_age_hours. Returns count removed."""
    if max_age_hours is None:
        max_age_hours = config.workspaces.stale_max_age_hours

    workspaces_dir = config.workspaces_path
    if not workspaces_dir.exists():
        return 0

    cutoff = time.time() - (max_age_hours * 3600)
    excluded = {p.resolve() for p in (exclude or [])}
    removed = 0

    for entry in workspaces_dir.iterdir():
        if not entry.is_dir() or entry.name == ".gitkeep":
            continue
        if entry.resolve() in excluded:
            continue
        if entry.stat().st_mtime < cutoff:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1

    return removed
