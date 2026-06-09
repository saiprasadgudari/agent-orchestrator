"""Orphan MCP process cleanup.

Finds and kills python processes running MCP servers (lib.mcp_server or
tools/*.py) whose parent (Claude Code) has died, leaving them orphaned.
Runs as a background daemon thread polling at a configurable interval.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time

import psutil

logger = logging.getLogger("maestro")


def find_orphan_mcp_processes() -> list[psutil.Process]:
    """Return MCP server processes whose parent (Claude) is dead.

    An orphan is a python/uv process whose command line includes one of our
    MCP server identifiers (``lib.mcp_server``, ``lib/mcp_server``, or
    any ``tools/<name>`` module) and whose parent PID is either 1
    (re-parented to init) or whose parent process no longer exists.

    Only matches processes whose executable is python, python3, or uv —
    not the claude binary.  The system prompt file path (passed via
    ``--append-system-prompt-file``) or resumed sessions can contain
    MCP pattern strings (e.g. ``tools.app`` in the context index), which
    causes the claude binary's cmdline to false-positive on the pattern
    check.  Under systemd-run claude has ppid=1, so without this
    executable filter the orphan cleanup kills live sessions.
    """
    # All patterns that identify our MCP server processes.
    _MCP_PATTERNS = (
        "lib.mcp_server", "lib/mcp_server",
        "lib.chat.mcp_server", "lib.start_chat_mcp", "start_chat_mcp",
        "tools.app", "tools/app",
    )

    # Only consider python/uv processes — the actual MCP server runtimes.
    # Excludes the claude binary whose cmdline may contain pattern strings
    # via --append-system-prompt-file path or resumed session data.
    _ALLOWED_NAMES = {"python", "python3", "uv"}

    orphans: list[psutil.Process] = []
    my_pid = os.getpid()

    for proc in psutil.process_iter(["pid", "ppid", "cmdline", "name"]):
        try:
            if proc.pid == my_pid:
                continue
            proc_name = proc.info.get("name") or ""
            if proc_name not in _ALLOWED_NAMES:
                continue
            cmdline = proc.info.get("cmdline") or []
            cmd_str = " ".join(cmdline)
            if not any(pat in cmd_str for pat in _MCP_PATTERNS):
                continue
            # Check if parent is alive.
            # On macOS, launchd (PID 1) reparents processes in more
            # situations than Linux init, so ppid<=1 has too many
            # false positives.  Use pid_exists() check on all platforms.
            ppid = proc.info.get("ppid", 0)
            if ppid <= 1 and sys.platform != "darwin":
                orphans.append(proc)
                continue
            if not psutil.pid_exists(ppid):
                orphans.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    return orphans


def cleanup_orphan_mcps() -> int:
    """Terminate orphaned MCP server processes. Returns count killed.

    Sends SIGTERM first, waits briefly, then SIGKILL if still alive.
    """
    orphans = find_orphan_mcp_processes()
    killed = 0
    for proc in orphans:
        try:
            logger.warning(
                "Terminating orphan MCP process PID %d (parent %d)",
                proc.pid,
                proc.ppid(),
            )
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except psutil.TimeoutExpired:
                proc.kill()
            killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return killed


def start_orphan_cleanup_thread(interval: int = 300) -> threading.Thread:
    """Start a daemon thread that periodically cleans up orphan MCP processes.

    Args:
        interval: Seconds between cleanup sweeps (default 300 = 5 min).

    Returns:
        The started daemon thread.
    """

    def _loop() -> None:
        while True:
            try:
                killed = cleanup_orphan_mcps()
                if killed:
                    logger.info("Orphan cleanup: killed %d process(es)", killed)
            except Exception:
                logger.exception("Error during orphan MCP cleanup")
            time.sleep(interval)

    thread = threading.Thread(target=_loop, daemon=True, name="orphan-cleanup")
    thread.start()
    return thread
