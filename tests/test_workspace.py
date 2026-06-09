"""Tests for lib.workspace — workspace lifecycle management.

Validates workspace creation, metadata, MCP config generation,
cleanup, and stale-workspace garbage collection.
All tests use temporary directories to avoid touching real workspaces.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import pytest

from lib.config import (
    AgentConfig,
    ChatConfig,
    ClaudeConfig,
    Config,
    LoggingConfig,
    MemoryConfig,
    SchedulerConfig,
    WorkspacesConfig,
)
from lib.workspace import (
    cleanup_stale_workspaces,
    cleanup_workspace,
    create_workspace,
    generate_hook_settings,
    generate_mcp_json,
)

# ── Fixtures ────────────────────────────────────────────────────────────


@pytest.fixture()
def isolated_config(tmp_path: Path) -> Config:
    """Config with workspaces and memory pointing to a temp directory."""
    return Config(
        agent=AgentConfig(
            admin_email="test@example.com",
            max_concurrent_sessions=1,
        ),
        chat=ChatConfig(
            store_path="/tmp/test-chat.db",
        ),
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


@pytest.fixture()
def workspace(isolated_config: Config) -> Path:
    """Create a workspace and return its path."""
    return create_workspace(
        isolated_config,
        stream="test-stream",
        topic="test-topic",
        user_email="user@example.com",
        session_id=str(uuid.uuid4()),
    )


# ── Creation Tests ──────────────────────────────────────────────────────


def test_create_workspace(isolated_config: Config) -> None:
    """create_workspace returns a Path to an existing directory with metadata."""
    ws = create_workspace(
        isolated_config,
        stream="engineering",
        topic="deploy",
        user_email="dev@example.com",
        session_id=str(uuid.uuid4()),
    )
    assert ws.exists()
    assert ws.is_dir()
    assert (ws / "metadata.json").exists()


def test_workspace_has_uuid_id(workspace: Path) -> None:
    """The workspace directory name is a valid UUID4 string."""
    uuid.UUID(workspace.name, version=4)  # raises ValueError if not valid UUID


def test_metadata_json_content(workspace: Path) -> None:
    """metadata.json contains all expected fields with correct values."""
    metadata = json.loads((workspace / "metadata.json").read_text())

    assert metadata["stream"] == "test-stream"
    assert metadata["topic"] == "test-topic"
    assert metadata["user_email"] == "user@example.com"
    assert "created_at" in metadata
    assert "session_id" in metadata
    # session_id should match the directory name
    assert metadata["session_id"] == workspace.name


# ── Cleanup Tests ───────────────────────────────────────────────────────


def test_cleanup_workspace(workspace: Path) -> None:
    """cleanup_workspace removes the directory entirely."""
    assert workspace.exists()
    cleanup_workspace(workspace)
    assert not workspace.exists()


def test_cleanup_nonexistent_workspace(tmp_path: Path) -> None:
    """cleanup_workspace on a nonexistent path does not raise."""
    bogus = tmp_path / "nonexistent-workspace"
    assert not bogus.exists()
    cleanup_workspace(bogus)  # should not raise


# ── MCP JSON Tests ──────────────────────────────────────────────────────


def test_generate_mcp_json(
    isolated_config: Config, workspace: Path
) -> None:
    """generate_mcp_json creates mcp.json with maestro, chat, and project-level servers."""
    mcp_path = generate_mcp_json(isolated_config, workspace)
    assert mcp_path.exists()
    assert mcp_path.name == "mcp.json"

    mcp_data = json.loads(mcp_path.read_text())
    servers = mcp_data["mcpServers"]
    assert "maestro" in servers
    assert "chat" in servers
    # app comes from .mcp.json at repo root
    assert "github-search" in servers


def test_mcp_json_maestro_env_vars(
    isolated_config: Config, workspace: Path
) -> None:
    """The maestro server has memory, scheduler, and chat env vars."""
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    env = mcp_data["mcpServers"]["maestro"]["env"]
    assert "MEMORY_BASE_PATH" in env
    assert "SCHEDULER_DB_PATH" in env
    assert "CHAT_STORE_PATH" in env
    assert env["MEMORY_BASE_PATH"]
    assert env["SCHEDULER_DB_PATH"]
    assert env["CHAT_STORE_PATH"]
    # maestro should NOT have workspace-specific env vars
    assert "WORKSPACE_PATH" not in env


def test_mcp_json_chat_srv_env_vars(
    isolated_config: Config, workspace: Path
) -> None:
    """The chat server has chat and workspace env vars."""
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    env = mcp_data["mcpServers"]["chat"]["env"]
    assert "CHAT_STORE_PATH" in env
    assert "WORKSPACE_PATH" in env
    assert env["CHAT_STORE_PATH"]
    assert env["WORKSPACE_PATH"]
    # chat should NOT have memory/scheduler env vars
    assert "MEMORY_BASE_PATH" not in env
    assert "SCHEDULER_DB_PATH" not in env


def test_mcp_json_trigger_message_id(
    isolated_config: Config, workspace: Path
) -> None:
    """TRIGGER_MESSAGE_ID appears in chat env when passed."""
    mcp_path = generate_mcp_json(isolated_config, workspace, trigger_message_id=12345)
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert chat_srv_env["TRIGGER_MESSAGE_ID"] == "12345"

    # maestro should NOT have TRIGGER_MESSAGE_ID
    maestro_env = mcp_data["mcpServers"]["maestro"]["env"]
    assert "TRIGGER_MESSAGE_ID" not in maestro_env


def test_mcp_json_no_trigger_message_id(
    isolated_config: Config, workspace: Path
) -> None:
    """TRIGGER_MESSAGE_ID is absent from chat env when not passed."""
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert "TRIGGER_MESSAGE_ID" not in chat_srv_env


def test_mcp_json_zulip_uses_local_entry_point(
    isolated_config: Config, workspace: Path
) -> None:
    """Chat server command uses lib.start_chat_mcp (local entry point with hooks)."""
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    chat_cmd = mcp_data["mcpServers"]["chat"]["args"][-1]
    assert "lib.start_chat_mcp" in chat_cmd
    assert "lib.start_chat_mcp" in chat_cmd


def test_mcp_json_session_id_and_dashboard_url(tmp_path: Path) -> None:
    """SESSION_ID and DASHBOARD_BASE_URL appear in chat env when both are configured."""
    config = Config(
        agent=AgentConfig(
            admin_email="test@example.com",
            dashboard_base_url="https://dash.example.com",
        ),
        chat=ChatConfig(store_path="/tmp/test-chat.db"),
        workspaces=WorkspacesConfig(base_path=str(tmp_path / "workspaces")),
        memory=MemoryConfig(base_path=str(tmp_path / "data")),
        scheduler=SchedulerConfig(),
        logging=LoggingConfig(),
        claude=ClaudeConfig(),
    )
    ws = create_workspace(config, "s", "t", "u@e.com", session_id="abc123def456")
    mcp_path = generate_mcp_json(config, ws, session_id="abc123def456")
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert chat_srv_env["SESSION_ID"] == "abc123def456"
    assert chat_srv_env["DASHBOARD_BASE_URL"] == "https://dash.example.com"


def test_mcp_json_no_dashboard_url(
    isolated_config: Config, workspace: Path
) -> None:
    """DASHBOARD_BASE_URL is absent when dashboard_base_url is not configured."""
    mcp_path = generate_mcp_json(isolated_config, workspace, session_id="abc123")
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert chat_srv_env["SESSION_ID"] == "abc123"
    assert "DASHBOARD_BASE_URL" not in chat_srv_env


def test_mcp_json_no_session_id(
    isolated_config: Config, workspace: Path
) -> None:
    """SESSION_ID is absent when session_id is not passed."""
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert "SESSION_ID" not in chat_srv_env


# ── Stale Workspace Cleanup Tests ───────────────────────────────────────


def test_cleanup_stale_workspaces(isolated_config: Config) -> None:
    """Workspaces older than max_age_hours are removed."""
    ws = create_workspace(
        isolated_config,
        stream="old-stream",
        topic="stale",
        user_email="old@example.com",
        session_id=str(uuid.uuid4()),
    )
    assert ws.exists()

    # Set mtime to 25 hours ago (stale_max_age_hours is 24)
    old_time = time.time() - (25 * 3600)
    os.utime(ws, (old_time, old_time))

    removed = cleanup_stale_workspaces(isolated_config)
    assert removed == 1
    assert not ws.exists()


def test_cleanup_stale_preserves_recent(isolated_config: Config) -> None:
    """Recent workspaces (mtime within threshold) are NOT removed."""
    ws = create_workspace(
        isolated_config,
        stream="fresh-stream",
        topic="active",
        user_email="active@example.com",
        session_id=str(uuid.uuid4()),
    )
    assert ws.exists()

    # mtime is already "now" by default -- well within 24 hours
    removed = cleanup_stale_workspaces(isolated_config)
    assert removed == 0
    assert ws.exists()


def test_cleanup_stale_preserves_gitkeep(
    isolated_config: Config,
) -> None:
    """The .gitkeep sentinel is never removed during stale cleanup."""
    ws_dir = isolated_config.workspaces_path
    ws_dir.mkdir(parents=True, exist_ok=True)

    gitkeep = ws_dir / ".gitkeep"
    gitkeep.touch()

    # Also create one stale workspace to ensure cleanup runs
    ws = create_workspace(
        isolated_config,
        stream="s",
        topic="t",
        user_email="u@e.com",
        session_id=str(uuid.uuid4()),
    )
    old_time = time.time() - (25 * 3600)
    os.utime(ws, (old_time, old_time))

    removed = cleanup_stale_workspaces(isolated_config)
    assert removed == 1
    assert gitkeep.exists(), ".gitkeep was removed but should be preserved"


# ── Project MCP Merge Tests ────────────────────────────────────────────


def test_mcp_json_app_from_project(
    isolated_config: Config, workspace: Path
) -> None:
    """App server is merged from .mcp.json with env var templates and cd prefix."""
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    app = mcp_data["mcpServers"]["github-search"]
    assert "env" in app
    # Values are ${VAR} templates — Claude Code expands them at runtime
    assert "GITHUB_TOKEN" in app["env"]
    # Command is prefixed with cd to PROJECT_ROOT for workspace portability
    assert app["args"][-1].startswith("cd ")


# ── SESSION_CHANNEL / SESSION_THREAD Tests ──────────────────────────────


def test_mcp_json_session_stream_topic(
    isolated_config: Config, workspace: Path
) -> None:
    """SESSION_CHANNEL and SESSION_THREAD appear in chat env when stream/topic are passed."""
    mcp_path = generate_mcp_json(
        isolated_config, workspace, stream="engineering", topic="deploy"
    )
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert chat_srv_env["SESSION_CHANNEL"] == "engineering"
    assert chat_srv_env["SESSION_THREAD"] == "deploy"


def test_mcp_json_session_stream_topic_absent_when_empty(
    isolated_config: Config, workspace: Path
) -> None:
    """SESSION_CHANNEL/SESSION_THREAD are absent when stream/topic are not passed."""
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert "SESSION_CHANNEL" not in chat_srv_env
    assert "SESSION_THREAD" not in chat_srv_env


def test_mcp_json_session_stream_excluded_for_scheduled(
    isolated_config: Config, workspace: Path
) -> None:
    """__scheduled__ stream does NOT inject SESSION_CHANNEL/SESSION_THREAD."""
    mcp_path = generate_mcp_json(
        isolated_config, workspace, stream="__scheduled__", topic="some-task"
    )
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert "SESSION_CHANNEL" not in chat_srv_env
    assert "SESSION_THREAD" not in chat_srv_env


def test_mcp_json_session_stream_without_topic(
    isolated_config: Config, workspace: Path
) -> None:
    """SESSION_CHANNEL is set but SESSION_THREAD is absent when topic is empty."""
    mcp_path = generate_mcp_json(
        isolated_config, workspace, stream="engineering", topic=""
    )
    mcp_data = json.loads(mcp_path.read_text())

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert chat_srv_env["SESSION_CHANNEL"] == "engineering"
    assert "SESSION_THREAD" not in chat_srv_env


# ── generate_hook_settings Tests ──────────────────────────────────────


def test_hook_settings_has_all_hook_types(
    isolated_config: Config, workspace: Path
) -> None:
    """Hook settings include all four hook categories: PreToolUse, PostToolUse,
    SessionStart, and PreCompact.

    Missing a hook type silently disables a critical feature (SSH guard,
    chat polling, compact recovery, compact notification).
    """
    settings_path = generate_hook_settings(isolated_config, workspace)
    settings = json.loads(settings_path.read_text())

    hooks = settings["hooks"]
    assert "PreToolUse" in hooks, "PreToolUse hooks missing (SSH guard, end_session guard)"
    assert "PostToolUse" in hooks, "PostToolUse hooks missing (chat polling)"
    assert "SessionStart" in hooks, "SessionStart hooks missing (compact recovery)"
    assert "PreCompact" in hooks, "PreCompact hooks missing (compact notification)"


def test_hook_settings_pre_tool_use_matchers(
    isolated_config: Config, workspace: Path
) -> None:
    """PreToolUse has a catch-all SSH guard and an end_session-specific guard."""
    settings_path = generate_hook_settings(isolated_config, workspace)
    settings = json.loads(settings_path.read_text())

    pre_tool = settings["hooks"]["PreToolUse"]
    matchers = [entry["matcher"] for entry in pre_tool]
    # Catch-all SSH guard (matcher="")
    assert "" in matchers, "Missing catch-all PreToolUse hook (SSH guard)"
    # end_session/sign_off guard
    end_session_matchers = [m for m in matchers if "end_session" in m]
    assert end_session_matchers, "Missing end_session guard PreToolUse hook"


def test_hook_settings_session_start_matchers(
    isolated_config: Config, workspace: Path
) -> None:
    """SessionStart has both 'startup' and 'compact' matchers.

    Missing either means compact recovery or initial context injection breaks.
    """
    settings_path = generate_hook_settings(isolated_config, workspace)
    settings = json.loads(settings_path.read_text())

    session_start = settings["hooks"]["SessionStart"]
    matchers = [entry["matcher"] for entry in session_start]
    assert "startup" in matchers, "Missing 'startup' SessionStart hook"
    assert "compact" in matchers, "Missing 'compact' SessionStart hook"


def test_hook_settings_strips_user_prompt_submit(
    isolated_config: Config, workspace: Path
) -> None:
    """UserPromptSubmit hooks are stripped for headless --pipe sessions.

    Async hooks deliver via additionalContext on next user turn; headless
    sessions have no subsequent turns, so these hooks are dead.
    """
    claude_dir = workspace / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)

    # The generated workspace settings must strip UserPromptSubmit hooks, which
    # never fire for headless sessions (no subsequent user turns).
    settings_path = generate_hook_settings(isolated_config, workspace)
    settings = json.loads(settings_path.read_text())
    assert "UserPromptSubmit" not in settings.get("hooks", {}), \
        "UserPromptSubmit should be stripped for headless sessions"


def test_hook_settings_deny_rules_for_shared_dbs(
    isolated_config: Config, workspace: Path
) -> None:
    """Settings deny Write/Edit on shared SQLite DBs.

    Without these rules, Claude Code tool calls could corrupt shared state
    (schedules.db, session_history.db, memory_index.db). MCP servers use
    direct Python I/O, unaffected by these rules.
    """
    settings_path = generate_hook_settings(isolated_config, workspace)
    settings = json.loads(settings_path.read_text())

    deny_list = settings["permissions"]["deny"]
    deny_text = " ".join(deny_list)

    for db_name in ("schedules.db", "session_history.db", "memory_index.db"):
        assert "Write(//" in deny_text and db_name in deny_text, \
            f"Missing Write deny rule for {db_name}"
        assert "Edit(//" in deny_text and db_name in deny_text, \
            f"Missing Edit deny rule for {db_name}"


def test_hook_settings_is_read_only(
    isolated_config: Config, workspace: Path
) -> None:
    """settings.json is chmod 0o444 so the agent can't remove guards mid-session.

    Claude Code writes permission grants to settings.local.json, not here.
    """
    settings_path = generate_hook_settings(isolated_config, workspace)
    mode = settings_path.stat().st_mode & 0o777
    assert mode == 0o444, f"settings.json should be read-only (0o444), got {oct(mode)}"


def test_hook_scripts_copied_to_workspace(
    isolated_config: Config, workspace: Path
) -> None:
    """Hook scripts are copied (not symlinked) into workspace/.hooks/.

    Symlinks would leak PROJECT_ROOT path, letting sessions browse source.
    """
    generate_hook_settings(isolated_config, workspace)
    hooks_dir = workspace / ".hooks"
    assert hooks_dir.is_dir()

    expected_scripts = ["guard_ssh.py", "guard_github.py", "guard_env_dump.py",
                        "chat_poll.sh", "end_session_guard.py",
                        "compact_context.sh", "compact_notify.py"]
    for script in expected_scripts:
        script_path = hooks_dir / script
        assert script_path.exists(), f"Hook script {script} not copied to workspace"
        assert not script_path.is_symlink(), f"{script} is a symlink — should be a copy"


def test_workspace_has_git_dir(isolated_config: Config) -> None:
    """Workspace has an empty .git/ dir so Claude Code treats it as project root.

    Without this, --setting-sources 'project' won't load workspace/.claude/ settings.
    """
    ws = create_workspace(
        isolated_config, "eng", "test", "u@e.com", session_id=str(uuid.uuid4())
    )
    git_dir = ws / ".git"
    assert git_dir.is_dir(), ".git directory missing — Claude Code won't treat workspace as project root"


def test_workspace_copies_claude_dirs(isolated_config: Config) -> None:
    """Workspace copies .claude/{agents,skills,commands} (not symlinks).

    Symlinks would let Claude Code resolve back to PROJECT_ROOT and browse source.
    """
    ws = create_workspace(
        isolated_config, "eng", "test", "u@e.com", session_id=str(uuid.uuid4())
    )
    claude_dir = ws / ".claude"
    assert claude_dir.is_dir()
    for subdir in ("agents", "skills", "commands"):
        d = claude_dir / subdir
        if d.exists():
            assert not d.is_symlink(), f".claude/{subdir} is a symlink — should be a copy"


# ── Project MCP cd-rewrite Tests ─────────────────────────────────────


def test_mcp_json_project_servers_cd_rewrite(
    isolated_config: Config, workspace: Path
) -> None:
    """Project-level MCP servers (.mcp.json) have their commands cd-prefixed.

    This ensures the MCP server runs from PROJECT_ROOT regardless of the
    workspace cwd. Without the rewrite, relative paths in MCP server commands
    would resolve against the workspace, not the project.
    """
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    # app comes from .mcp.json — its command should be cd-prefixed
    if "app" in mcp_data["mcpServers"]:
        app = mcp_data["mcpServers"]["github-search"]
        if app.get("command") == "bash":
            inner = app["args"][-1]
            assert inner.startswith("cd "), \
                "Project MCP server command not cd-prefixed for workspace portability"


def test_mcp_json_maestro_not_from_project_mcp(
    isolated_config: Config, workspace: Path
) -> None:
    """maestro and chat servers are NOT sourced from .mcp.json.

    They're injected with runtime env vars. Adding them to .mcp.json gets
    silently overridden — injected servers require WORKSPACE_PATH, SESSION_ID,
    etc. that aren't available at static-config time.
    """
    mcp_path = generate_mcp_json(isolated_config, workspace)
    mcp_data = json.loads(mcp_path.read_text())

    # maestro and chat should have session-specific env vars
    wb_env = mcp_data["mcpServers"]["maestro"]["env"]
    assert "MEMORY_BASE_PATH" in wb_env, "maestro missing session-specific env vars"

    chat_srv_env = mcp_data["mcpServers"]["chat"]["env"]
    assert "WORKSPACE_PATH" in chat_srv_env, "chat missing session-specific env vars"
