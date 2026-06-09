"""Typed configuration loader.

Reads config/config.yaml and returns a fully-typed Config dataclass.
All relative paths resolve against PROJECT_ROOT (the repo root).
"""

from __future__ import annotations

import logging
import random
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger("maestro")

PROJECT_ROOT = Path(__file__).parent.parent.resolve()


# ── Section dataclasses ──────────────────────────────────────────────


@dataclass(frozen=True)
class AgentConfig:
    admin_email: str = ""
    max_concurrent_sessions: int = 20
    max_concurrent_inits: int = 5   # concurrent session init (Popen) limit
    session_init_timeout: int = 300
    http_port: int = 8150
    dashboard_base_url: str = ""
    index_url: str = ""       # URL to fetch knowledge base (empty = skip, use cache)
    timezone: str = ""        # IANA timezone for display (empty = UTC)
    transcript_polling: bool = True  # Poll drive for meeting transcripts

    def __post_init__(self) -> None:
        if (
            not isinstance(self.session_init_timeout, int)
            or isinstance(self.session_init_timeout, bool)
            or self.session_init_timeout <= 0
        ):
            raise ValueError("agent.session_init_timeout must be a positive integer")


@dataclass(frozen=True)
class ChatConfig:
    backend: str = "local"           # chat backend adapter ("local" reference impl)
    store_path: str = "./data/chat.db"  # local backend store location


@dataclass(frozen=True)
class WorkspacesConfig:
    base_path: str = "./workspaces"
    cleanup_on_end: bool = True
    stale_max_age_hours: int = 24


@dataclass(frozen=True)
class MemoryConfig:
    base_path: str = "./data"
    auto_inject: bool = True
    injection_threshold: float = 0.3
    injection_max_entries: int = 5


@dataclass(frozen=True)
class SchedulerConfig:
    enabled: bool = True
    job_store: str = "./data/schedules.db"


@dataclass(frozen=True)
class LoggingConfig:
    session_log_max_bytes: int = 10_485_760
    session_log_backup_count: int = 5


@dataclass(frozen=True)
class ClaudeConfig:
    command: str = "claude"
    flags: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    model_weights: dict[str, int] = field(default_factory=dict)

    def select_model(self) -> str | None:
        """Pick a model string based on configured weights. Returns None if no weights set."""
        if not self.model_weights:
            return None
        models = list(self.model_weights.keys())
        weights = list(self.model_weights.values())
        # Guard against a misconfigured all-zero/negative split: random.choices
        # raises ValueError on total weight <= 0, which would crash every spawn.
        # Treat it as disabled instead.
        if not any(w > 0 for w in weights):
            return None
        return random.choices(models, weights=weights, k=1)[0]


@dataclass(frozen=True)
class SandboxConfig:
    enabled: bool = True
    user: str = "agent"  # override in config.yaml per deployment


@dataclass(frozen=True)
class AccessControlConfig:
    block_guests: bool = True
    guest_whitelist: list[str] = field(default_factory=list)


# ── Top-level Config ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Config:
    name: str = "agent"  # bot identity — drives service name, log labels
    agent: AgentConfig = field(default_factory=AgentConfig)
    chat: ChatConfig = field(default_factory=ChatConfig)
    workspaces: WorkspacesConfig = field(default_factory=WorkspacesConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    claude: ClaudeConfig = field(default_factory=ClaudeConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    access_control: AccessControlConfig = field(default_factory=AccessControlConfig)

    @property
    def chat_store_path(self) -> Path:
        if self.chat.store_path.startswith("~"):
            return _resolve_sandbox(self.chat.store_path, self._sandbox_home)
        return _resolve(self.chat.store_path)

    @property
    def workspaces_path(self) -> Path:
        if self.workspaces.base_path.startswith("~"):
            return _resolve_sandbox(self.workspaces.base_path, self._sandbox_home)
        return _resolve(self.workspaces.base_path)

    @property
    def memory_path(self) -> Path:
        if self.memory.base_path.startswith("~"):
            return _resolve_sandbox(self.memory.base_path, self._sandbox_home)
        return _resolve(self.memory.base_path)

    @property
    def scheduler_db_path(self) -> Path:
        return _resolve(self.scheduler.job_store)

    @property
    def sandbox_enabled(self) -> bool:
        """Whether systemd sandbox is active (Linux + sandbox.enabled)."""
        return sys.platform == "linux" and self.sandbox.enabled

    @property
    def _sandbox_home(self) -> Path:
        """Sandbox user's home — pwd lookup when sandboxed, Path.home() otherwise."""
        if self.sandbox_enabled:
            return self.sandbox_user_home
        return Path.home()

    @property
    def sandbox_user_home(self) -> Path:
        """Resolve sandbox user's home dir from /etc/passwd. Linux only."""
        import pwd
        return Path(pwd.getpwnam(self.sandbox.user).pw_dir)


# ── Helpers ──────────────────────────────────────────────────────────


def _resolve(rel: str) -> Path:
    """Resolve a config-relative path against PROJECT_ROOT."""
    p = Path(rel)
    if p.is_absolute():
        return p
    return (PROJECT_ROOT / p).resolve()


def _resolve_sandbox(rel: str, sandbox_home: Path) -> Path:
    """Expand ``~/...`` against *sandbox_home*, else delegate to _resolve."""
    if rel.startswith("~/") or rel == "~":
        return sandbox_home / rel[2:]
    return _resolve(rel)


def _build_section(cls: type, data: dict[str, Any] | None) -> Any:
    """Build a dataclass instance, silently dropping unknown keys."""
    if not data:
        return cls()
    valid_keys = {f.name for f in fields(cls)}
    filtered = {k: v for k, v in data.items() if k in valid_keys}
    return cls(**filtered)


# ── Public API ───────────────────────────────────────────────────────


def _load_tokens() -> dict[str, str]:
    """Load email→token mapping from config/oauth.yaml. Returns empty dict if missing/malformed."""
    config_path = PROJECT_ROOT / "config" / "oauth.yaml"
    if not config_path.exists():
        return {}
    try:
        with open(config_path) as f:
            raw = yaml.safe_load(f) or {}
    except yaml.YAMLError:
        return {}
    tokens = raw.get("tokens", {})
    if not isinstance(tokens, dict):
        return {}
    return {str(k): str(v) for k, v in tokens.items() if v is not None}


def load_auth(key: str | None = None) -> str | None:
    """Return an OAuth token from config/oauth.yaml.

    Args:
        key: Email address to look up. If None, picks a random token.

    Returns:
        Token string, or None if no tokens available (or key not found).
    """
    _, token = load_auth_with_email(key)
    return token


_rate_limited: dict[str, float] = {}  # email → resets_at Unix timestamp


def mark_rate_limited(email: str, resets_at: float) -> None:
    """Record that an OAuth token is rate-limited until *resets_at* (Unix ts)."""
    _rate_limited[email] = resets_at
    logger.info("Marked %s rate-limited until %s", email, resets_at)


def load_auth_with_email(key: str | None = None) -> tuple[str, str | None]:
    """Return (email, token) from config/oauth.yaml.

    Args:
        key: Email address to look up. If None, picks a random available token.

    Returns:
        (email, token) tuple. email is "" and token is None if unavailable.
    """
    import secrets
    import time

    tokens = _load_tokens()
    if not tokens:
        return "", None

    if key is not None:
        token = tokens.get(key)
        if token:
            logger.info("OAuth token for session: %s", key)
        return key, token

    # Random pick — skip rate-limited tokens
    now = time.time()
    # Clean expired entries
    expired = [e for e, ts in list(_rate_limited.items()) if ts <= now]
    for e in expired:
        _rate_limited.pop(e, None)

    available = {e: t for e, t in tokens.items() if t and e not in _rate_limited}
    if not available:
        logger.warning("All OAuth tokens rate-limited")
        return "", None

    email = secrets.choice(list(available.keys()))
    token = tokens.get(email)
    if token:
        logger.info("OAuth token for session: %s", email)
    return email, token


def load_config(config_path: str | Path | None = None) -> Config:
    """Load and return a typed Config from a YAML file.

    Args:
        config_path: Path to config YAML. Defaults to config/config.yaml
                     relative to PROJECT_ROOT.
    """
    if config_path is None:
        config_path = PROJECT_ROOT / "config" / "config.yaml"
    else:
        config_path = Path(config_path)

    with open(config_path) as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}

    return Config(
        name=raw.get("name", "agent"),
        agent=_build_section(AgentConfig, raw.get("agent")),
        chat=_build_section(ChatConfig, raw.get("chat")),
        workspaces=_build_section(WorkspacesConfig, raw.get("workspaces")),
        memory=_build_section(MemoryConfig, raw.get("memory")),
        scheduler=_build_section(SchedulerConfig, raw.get("scheduler")),
        logging=_build_section(LoggingConfig, raw.get("logging")),
        claude=_build_section(ClaudeConfig, raw.get("claude")),
        sandbox=_build_section(SandboxConfig, raw.get("sandbox")),
        access_control=_build_section(AccessControlConfig, raw.get("access_control")),
    )
