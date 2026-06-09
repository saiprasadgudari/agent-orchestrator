"""Shared data models for the listener subsystem.

These dataclasses are the shared vocabulary between listener.py (facade),
session_spawn.py (creates instances), session_monitor.py (reads them),
and http_server.py (inspects them via getattr).

Extracted to a neutral module to break the circular import between
listener.py and session_spawn.py.
"""

from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path


@dataclass
class ActiveSession:
    """Tracks a running Claude Code session."""

    stream: str
    topic: str
    process: subprocess.Popen | None
    workspace: Path
    started_at: float
    session_id: str = ""
    claude_session_id: str = ""
    log_file: Path | None = None
    log_handle: object | None = None
    trigger_message_id: int | None = None
    user_email: str = ""
    unit_name: str | None = None
    stop_event: threading.Event | None = None  # signals poller to stop
    oauth_email: str = ""  # email whose OAuth token was used
    trigger_type: str = ""  # mention, scheduled_stream, scheduled_dm, transcript, ...
    trigger_ref: str = ""   # external ID: message_id, job_id, doc_id, ...
    init_semaphore_held: bool = False  # True while holding init_semaphore permit
    resume_attempts: int = 0
    model: str = ""  # model requested at spawn (A/B arm or configured default), [1m] stripped


@dataclass
class QueuedRequest:
    """A mention that arrived while all session slots were occupied."""

    stream: str
    topic: str
    user_email: str
    queued_at: float
    prompt_override: str = ""
    trigger_message_id: int | None = None
    mention_email: str = ""
    skip_memory: bool = False
    trigger_type: str = ""
    trigger_ref: str = ""
    display_name: str = ""
