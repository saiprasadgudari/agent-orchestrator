"""Global npm package cache for MCP servers.

Eliminates npx concurrency bottleneck by pre-installing packages globally
and resolving bare binaries at session spawn time.  npx is not
concurrency-safe (npm/cli#6955) — a burst of concurrent npx processes
can cause multi-second tail latency and MCP connection failures.

Usage:
    # Listener startup — force-sync all npx packages from .mcp.json
    ensure_fresh(max_age_hours=0)

    # Session spawn — no-op if fresh, background update if stale
    ensure_fresh(max_age_hours=24)

    # Resolve an npx server config to its global binary
    cfg = resolve_npx_to_global(cfg)

Path resolution:
    NPM_GLOBAL_PREFIX defaults to ~/.npm/global (expanding ~ at import
    time).  When the listener runs as root (systemd), call
    ``set_home(sandbox_home)`` before any other function to point at the
    sandbox user's home instead.
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# ── Configurable home directory ─────────────────────────────────────
# Module-level paths, reconfigured via set_home() when the listener
# runs as root but packages live under the sandbox user's home.
_npm_global_prefix = Path.home() / ".npm" / "global"
_npm_global_bin = _npm_global_prefix / "bin"
_marker = _npm_global_prefix / ".last_sync"
_sync_lock = threading.Lock()


def set_home(home: Path) -> None:
    """Reconfigure global npm paths to use a specific home directory.

    Call this once at listener startup before ensure_fresh(), when the
    listener process runs as root but npm packages live under the
    sandbox user's home (e.g. /home/agent/.npm/global/).
    """
    global _npm_global_prefix, _npm_global_bin, _marker
    _npm_global_prefix = home / ".npm" / "global"
    _npm_global_bin = _npm_global_prefix / "bin"
    _marker = _npm_global_prefix / ".last_sync"


def _strip_version(pkg_spec: str) -> str:
    """Strip version suffix from an npm package specifier.

    Examples:
        'mcp-remote@latest'                    -> 'mcp-remote'
        '@circleci/mcp-server-circleci@latest' -> '@circleci/mcp-server-circleci'
        '@notionhq/notion-mcp-server'          -> '@notionhq/notion-mcp-server'
        'mcp-remote@0.3.2'                     -> 'mcp-remote'
        '@org/pkg@1.2.3'                       -> '@org/pkg'
    """
    if pkg_spec.startswith("@"):
        # Scoped: @scope/name or @scope/name@version
        at = pkg_spec.find("@", 1)
        return pkg_spec[:at] if at > 0 else pkg_spec
    return pkg_spec.split("@", 1)[0]


def _extract_npx_packages() -> list[str]:
    """Parse .mcp.json and return deduplicated npm package specifiers."""
    mcp_json = PROJECT_ROOT / ".mcp.json"
    if not mcp_json.exists():
        return []
    try:
        data = json.loads(mcp_json.read_text())
    except (json.JSONDecodeError, OSError):
        return []

    seen: set[str] = set()
    packages: list[str] = []
    for cfg in data.get("mcpServers", {}).values():
        if cfg.get("command") != "npx":
            continue
        args = cfg.get("args", [])
        for arg in args:
            if arg.startswith("-"):
                continue
            # First non-flag arg is the package specifier
            if arg not in seen:
                seen.add(arg)
                packages.append(arg)
            break
    return packages


def _do_sync(packages: list[str]) -> bool:
    """Run npm install -g for the given packages. Returns True on success."""
    if not packages:
        return True
    cmd = [
        "npm", "install", "-g",
        "--prefix", str(_npm_global_prefix),
        "--cache", "/tmp/npm-sync-cache",
        *packages,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode == 0:
            _marker.parent.mkdir(parents=True, exist_ok=True)
            _marker.touch()
            logger.info("npm global sync OK: %s", " ".join(packages))
            return True
        else:
            logger.warning("npm global sync failed (rc=%d): %s", result.returncode, result.stderr[:500])
            return False
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("npm global sync error: %s", e)
        return False


def ensure_fresh(max_age_hours: float = 24) -> None:
    """Ensure global npm packages are installed and fresh.

    Args:
        max_age_hours: Maximum age before triggering a sync.
            0 = force sync (blocking). >0 = background sync if stale.
    """
    packages = _extract_npx_packages()
    if not packages:
        return

    # Check freshness
    if max_age_hours > 0 and _marker.exists():
        age_hours = (time.time() - _marker.stat().st_mtime) / 3600
        if age_hours < max_age_hours:
            return  # fresh enough

    if max_age_hours == 0:
        # Blocking sync at startup
        if _sync_lock.acquire(blocking=True, timeout=130):
            try:
                _do_sync(packages)
            finally:
                _sync_lock.release()
        else:
            logger.warning("npm global sync: lock timeout after 130s, skipping")
    else:
        # Background sync — don't block session spawn
        if _sync_lock.acquire(blocking=False):
            def _bg():
                try:
                    _do_sync(packages)
                finally:
                    _sync_lock.release()
            threading.Thread(target=_bg, daemon=True, name="npm-sync").start()


def resolve_npx_to_global(cfg: dict) -> dict:
    """Rewrite an npx MCP server config to use the global binary if available.

    Given a config like:
        {"command": "npx", "args": ["mcp-remote@latest", "https://..."]}
    or:
        {"command": "npx", "args": ["-y", "@circleci/mcp-server-circleci@latest"]}

    Resolves the package to its global binary and rewrites the config.
    Returns the config unchanged if no global binary is found.
    """
    if cfg.get("command") != "npx":
        return cfg

    args = list(cfg.get("args", []))
    if not args:
        return cfg

    # Find the package specifier (first non-flag arg)
    pkg_idx = None
    pkg_spec = None
    for i, arg in enumerate(args):
        if not arg.startswith("-"):
            pkg_idx = i
            pkg_spec = arg
            break

    if pkg_spec is None:
        return cfg

    pkg_name = _strip_version(pkg_spec)
    binary = _find_binary_for_package(pkg_name)
    if binary is None:
        return cfg  # no global install, keep npx

    # Rewrite: drop npx flags (everything before the package specifier
    # that starts with -) and the package specifier itself.
    remaining_args = [a for i, a in enumerate(args)
                      if i != pkg_idx and not (i < pkg_idx and a.startswith("-"))]
    cfg = dict(cfg)  # don't mutate the original
    cfg["command"] = str(binary)
    cfg["args"] = remaining_args
    return cfg


def _find_binary_for_package(pkg_name: str) -> Path | None:
    """Find the global binary for a package name.

    Handles scoped packages like @circleci/mcp-server-circleci
    where the binary name is the last component.
    """
    if not _npm_global_bin.is_dir():
        return None

    # Try exact match first (unscoped packages like mcp-remote)
    exact = _npm_global_bin / pkg_name
    if exact.is_file():
        return exact

    # For scoped packages (@org/name), binary is usually the name part
    if "/" in pkg_name:
        short_name = pkg_name.split("/")[-1]
        short = _npm_global_bin / short_name
        if short.is_file():
            return short

    # Check npm's global package metadata for the bin mapping
    pkg_dir = _npm_global_prefix / "lib" / "node_modules" / pkg_name
    pkg_json = pkg_dir / "package.json"
    if pkg_json.is_file():
        try:
            meta = json.loads(pkg_json.read_text())
            bin_field = meta.get("bin", {})
            if isinstance(bin_field, str):
                candidate = _npm_global_bin / pkg_name.split("/")[-1]
                if candidate.is_file():
                    return candidate
            elif isinstance(bin_field, dict):
                for bin_name in bin_field:
                    candidate = _npm_global_bin / bin_name
                    if candidate.is_file():
                        return candidate
        except (json.JSONDecodeError, OSError):
            pass

    return None
