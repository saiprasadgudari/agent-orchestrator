"""Tests for lib.config — typed configuration loader.

Validates that config/config.yaml is loaded correctly into typed dataclasses,
that path resolution works, and that the frozen-dataclass invariant holds.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
import yaml

from lib.config import (
    PROJECT_ROOT,
    AgentConfig,
    ChatConfig,
    ClaudeConfig,
    Config,
    LoggingConfig,
    MemoryConfig,
    SandboxConfig,
    SchedulerConfig,
    WorkspacesConfig,
    _build_section,
    _resolve_sandbox,
    load_config,
)

# ── Fixtures ────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def cfg() -> Config:
    """Load the default config/config.yaml once for the module."""
    return load_config()


# ── Tests ───────────────────────────────────────────────────────────────


def test_name_field(cfg: Config) -> None:
    """Top-level name field matches config.yaml."""
    assert cfg.name == "maestro"


def test_name_default(tmp_path: Path) -> None:
    """name defaults to 'agent' when not in YAML."""
    custom_yaml = tmp_path / "no-name.yaml"
    custom_yaml.write_text(yaml.dump({"agent": {"admin_email": "test@example.com"}}))
    cfg = load_config(custom_yaml)
    assert cfg.name == "agent"


def test_load_default_config(cfg: Config) -> None:
    """load_config() returns a Config with all sections populated."""
    assert isinstance(cfg, Config)
    assert isinstance(cfg.agent, AgentConfig)
    assert isinstance(cfg.chat, ChatConfig)
    assert isinstance(cfg.workspaces, WorkspacesConfig)
    assert isinstance(cfg.memory, MemoryConfig)
    assert isinstance(cfg.scheduler, SchedulerConfig)
    assert isinstance(cfg.logging, LoggingConfig)
    assert isinstance(cfg.claude, ClaudeConfig)
    assert isinstance(cfg.sandbox, SandboxConfig)


def test_agent_section(cfg: Config) -> None:
    """Agent section matches config.yaml values."""
    assert cfg.agent.admin_email == "admin@example.com"
    assert cfg.agent.max_concurrent_sessions == 25
    assert cfg.agent.max_concurrent_inits == 5
    assert cfg.agent.session_init_timeout == 300
    assert cfg.agent.http_port == 8150
    assert cfg.agent.dashboard_base_url == "http://localhost:8150"
    assert cfg.agent.index_url == ""
    assert cfg.agent.timezone == "America/Los_Angeles"


def test_zulip_section(cfg: Config) -> None:
    """Chat section matches config.yaml values."""
    assert cfg.chat.store_path == "./data/chat.db"



def test_workspaces_section(cfg: Config) -> None:
    """Workspaces section matches config.yaml values."""
    assert cfg.workspaces.base_path == "~/workspaces"
    assert cfg.workspaces.cleanup_on_end is True
    assert cfg.workspaces.stale_max_age_hours == 24


def test_memory_section(cfg: Config) -> None:
    """Memory section matches config.yaml values."""
    assert cfg.memory.base_path == "./data"


def test_scheduler_section(cfg: Config) -> None:
    """Scheduler section matches config.yaml values."""
    assert cfg.scheduler.enabled is True
    assert cfg.scheduler.job_store == "./data/schedules.db"


def test_logging_section(cfg: Config) -> None:
    """Logging section matches config.yaml values."""
    assert cfg.logging.session_log_max_bytes == 10_485_760
    assert cfg.logging.session_log_backup_count == 5


def test_path_properties(tmp_path: Path) -> None:
    """Config path properties return absolute Path objects."""
    custom_yaml = tmp_path / "paths.yaml"
    custom_yaml.write_text(yaml.dump({
        "workspaces": {"base_path": "./workspaces"},
        "memory": {"base_path": "./data"},
    }))
    cfg = load_config(custom_yaml)

    assert isinstance(cfg.chat_store_path, Path)
    assert isinstance(cfg.workspaces_path, Path)
    assert isinstance(cfg.memory_path, Path)
    assert isinstance(cfg.scheduler_db_path, Path)

    assert cfg.chat_store_path.is_absolute()
    assert cfg.workspaces_path.is_absolute()
    assert cfg.memory_path.is_absolute()
    assert cfg.scheduler_db_path.is_absolute()


def test_paths_resolve_against_project_root() -> None:
    """Non-tilde paths resolve under PROJECT_ROOT."""
    custom_yaml = PROJECT_ROOT / "config" / "config.yaml"
    # Build a config with non-tilde paths to test PROJECT_ROOT resolution
    cfg = load_config(custom_yaml)
    # memory still uses ./data (non-tilde), so it should be under PROJECT_ROOT
    assert str(cfg.memory_path).startswith(str(PROJECT_ROOT)), (
        f"{cfg.memory_path} is not under PROJECT_ROOT ({PROJECT_ROOT})"
    )


def test_load_custom_path(tmp_path: Path) -> None:
    """Loading a custom YAML produces a valid Config."""
    custom_yaml = tmp_path / "custom.yaml"
    custom_yaml.write_text(
        yaml.dump(
            {
                "agent": {"max_concurrent_sessions": 1},
                "chat": {"store_path": "/tmp/custom-chat.db"},
            }
        )
    )

    cfg = load_config(custom_yaml)
    assert cfg.agent.max_concurrent_sessions == 1
    assert cfg.chat.store_path == "/tmp/custom-chat.db"
    # Sections not in yaml should get defaults
    assert cfg.workspaces.base_path == "./workspaces"


def test_agent_session_init_timeout_default(tmp_path: Path) -> None:
    """session_init_timeout defaults to 300 when absent."""
    custom_yaml = tmp_path / "minimal.yaml"
    custom_yaml.write_text(yaml.dump({"agent": {"admin_email": "test@example.com"}}))

    cfg = load_config(custom_yaml)
    assert cfg.agent.session_init_timeout == 300


def test_agent_session_init_timeout_custom(tmp_path: Path) -> None:
    """session_init_timeout is read from YAML when provided."""
    custom_yaml = tmp_path / "init-timeout.yaml"
    custom_yaml.write_text(yaml.dump({"agent": {"session_init_timeout": 7}}))

    cfg = load_config(custom_yaml)
    assert cfg.agent.session_init_timeout == 7


@pytest.mark.parametrize("value", [None, "300", 0, -1, True])
def test_agent_session_init_timeout_invalid(tmp_path: Path, value: object) -> None:
    """session_init_timeout must be a positive integer."""
    custom_yaml = tmp_path / "bad-init-timeout.yaml"
    custom_yaml.write_text(yaml.dump({"agent": {"session_init_timeout": value}}))

    with pytest.raises(ValueError, match="session_init_timeout"):
        load_config(custom_yaml)


def test_build_section_drops_unknown_keys() -> None:
    """_build_section silently ignores keys not in the dataclass."""
    data = {
        "admin_email": "me@example.com",
        "totally_unknown": True,
        "another_unknown": 42,
    }
    result = _build_section(AgentConfig, data)
    assert isinstance(result, AgentConfig)
    assert result.admin_email == "me@example.com"
    # Unknown keys should not appear as attributes
    assert not hasattr(result, "totally_unknown")
    assert not hasattr(result, "another_unknown")


def test_frozen_dataclasses(cfg: Config) -> None:
    """Config and its sections are frozen: attribute assignment raises."""
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.agent = AgentConfig()  # type: ignore[misc]

    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.agent.admin_email = "changed"  # type: ignore[misc]

    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.chat.store_path = "changed"  # type: ignore[misc]

    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.workspaces.cleanup_on_end = False  # type: ignore[misc]

    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.scheduler.enabled = False  # type: ignore[misc]


def test_dashboard_base_url_default(tmp_path: Path) -> None:
    """dashboard_base_url defaults to empty string when not in YAML."""
    custom_yaml = tmp_path / "no-dashboard.yaml"
    custom_yaml.write_text(
        yaml.dump({"agent": {"admin_email": "test@example.com"}})
    )

    cfg = load_config(custom_yaml)
    assert cfg.agent.dashboard_base_url == ""


def test_dashboard_base_url_custom(tmp_path: Path) -> None:
    """dashboard_base_url is read from YAML when provided."""
    custom_yaml = tmp_path / "dashboard.yaml"
    custom_yaml.write_text(
        yaml.dump({
            "agent": {"dashboard_base_url": "http://localhost:9000"}
        })
    )

    cfg = load_config(custom_yaml)
    assert cfg.agent.dashboard_base_url == "http://localhost:9000"


def test_sandbox_section(cfg: Config) -> None:
    """Sandbox section matches config.yaml values."""
    assert cfg.sandbox.user == "agent"


def test_sandbox_defaults(tmp_path: Path) -> None:
    """SandboxConfig defaults when not in YAML."""
    custom_yaml = tmp_path / "no-sandbox.yaml"
    custom_yaml.write_text(yaml.dump({"agent": {"admin_email": "test@example.com"}}))

    cfg = load_config(custom_yaml)
    assert cfg.sandbox.user == "agent"


def test_sandbox_custom(tmp_path: Path) -> None:
    """SandboxConfig reads custom values from YAML."""
    custom_yaml = tmp_path / "sandbox.yaml"
    custom_yaml.write_text(yaml.dump({"sandbox": {"user": "testbot"}}))

    cfg = load_config(custom_yaml)
    assert cfg.sandbox.user == "testbot"


def test_agent_timezone_and_index_url_defaults(tmp_path: Path) -> None:
    """timezone and index_url default to empty string when not in YAML."""
    custom_yaml = tmp_path / "minimal.yaml"
    custom_yaml.write_text(yaml.dump({"agent": {"admin_email": "test@example.com"}}))

    cfg = load_config(custom_yaml)
    assert cfg.agent.timezone == ""
    assert cfg.agent.index_url == ""


# ── Tilde expansion tests ──────────────────────────────────────────────


def test_resolve_sandbox_tilde(tmp_path: Path) -> None:
    """~/workspaces expands to sandbox_home/workspaces."""
    result = _resolve_sandbox("~/workspaces", tmp_path)
    assert result == tmp_path / "workspaces"


def test_resolve_sandbox_bare_tilde(tmp_path: Path) -> None:
    """Bare ~ expands to sandbox_home itself."""
    result = _resolve_sandbox("~", tmp_path)
    assert result == tmp_path


def test_resolve_sandbox_no_tilde() -> None:
    """Non-tilde paths delegate to _resolve (PROJECT_ROOT-relative)."""
    result = _resolve_sandbox("./workspaces", Path("/fake/home"))
    assert str(result).startswith(str(PROJECT_ROOT))


def test_tilde_workspaces_path(tmp_path: Path) -> None:
    """Config with ~/workspaces expands to sandbox user's home when sandboxed."""
    from types import SimpleNamespace
    from unittest.mock import patch

    custom_yaml = tmp_path / "tilde.yaml"
    custom_yaml.write_text(yaml.dump({
        "workspaces": {"base_path": "~/workspaces"},
    }))
    cfg = load_config(custom_yaml)
    fake_home = tmp_path / "sandbox_home"
    fake_home.mkdir()
    fake_pw = SimpleNamespace(pw_dir=str(fake_home))
    with (
        patch("lib.config.sys.platform", "linux"),
        patch("pwd.getpwnam", return_value=fake_pw),
    ):
        # Should NOT be under PROJECT_ROOT — should be under sandbox home
        assert not str(cfg.workspaces_path).startswith(str(PROJECT_ROOT))
        assert cfg.workspaces_path == fake_home / "workspaces"


def test_tilde_memory_path(tmp_path: Path) -> None:
    """Config with ~/data expands to sandbox user's home when sandboxed."""
    from types import SimpleNamespace
    from unittest.mock import patch

    custom_yaml = tmp_path / "tilde.yaml"
    custom_yaml.write_text(yaml.dump({
        "memory": {"base_path": "~/data"},
    }))
    cfg = load_config(custom_yaml)
    fake_home = tmp_path / "sandbox_home"
    fake_home.mkdir()
    fake_pw = SimpleNamespace(pw_dir=str(fake_home))
    with (
        patch("lib.config.sys.platform", "linux"),
        patch("pwd.getpwnam", return_value=fake_pw),
    ):
        assert not str(cfg.memory_path).startswith(str(PROJECT_ROOT))
        assert cfg.memory_path == fake_home / "data"


def test_non_tilde_workspaces_still_works(tmp_path: Path) -> None:
    """Non-tilde workspaces path still resolves against PROJECT_ROOT."""
    custom_yaml = tmp_path / "no-tilde.yaml"
    custom_yaml.write_text(yaml.dump({
        "workspaces": {"base_path": "./workspaces"},
    }))
    cfg = load_config(custom_yaml)
    assert str(cfg.workspaces_path).startswith(str(PROJECT_ROOT))


# ── Model weights A/B testing ─────────────────────────────────────────


def test_model_weights_empty_returns_none() -> None:
    """select_model() returns None when model_weights is empty."""
    cc = ClaudeConfig(model_weights={})
    assert cc.select_model() is None


def test_model_weights_single_model() -> None:
    """select_model() always picks the only model when weight is 100."""
    cc = ClaudeConfig(model_weights={"claude-opus-4-8[1m]": 100})
    for _ in range(10):
        assert cc.select_model() == "claude-opus-4-8[1m]"


def test_model_weights_distribution() -> None:
    """select_model() picks from both models over many calls."""
    cc = ClaudeConfig(model_weights={
        "claude-opus-4-6[1m]": 50,
        "claude-opus-4-8[1m]": 50,
    })
    picks = {cc.select_model() for _ in range(100)}
    assert "claude-opus-4-6[1m]" in picks
    assert "claude-opus-4-8[1m]" in picks


def test_model_weights_from_yaml(tmp_path: Path) -> None:
    """model_weights loads from YAML config."""
    custom_yaml = tmp_path / "ab.yaml"
    custom_yaml.write_text(yaml.dump({
        "claude": {
            "model_weights": {
                "claude-opus-4-6[1m]": 50,
                "claude-opus-4-8[1m]": 50,
            }
        }
    }))
    cfg = load_config(custom_yaml)
    assert len(cfg.claude.model_weights) == 2
    assert cfg.claude.select_model() in (
        "claude-opus-4-6[1m]", "claude-opus-4-8[1m]"
    )
