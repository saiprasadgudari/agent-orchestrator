"""Tests for lib.session_resume."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

from lib.config import AgentConfig, Config, SandboxConfig
from lib.models import ActiveSession
from lib.session_resume import resume_session


class _TimeoutSemaphore:
    def __init__(self) -> None:
        self.timeout: int | None = None
        self.releases = 0

    def acquire(self, timeout: int | None = None) -> bool:
        self.timeout = timeout
        return False

    def release(self) -> None:
        self.releases += 1


class _FakeListener:
    def __init__(self, workspace: Path) -> None:
        self.config = Config(
            agent=AgentConfig(session_init_timeout=9),
            sandbox=SandboxConfig(enabled=False),
        )
        self.sessions_lock = threading.Lock()
        self.active_sessions = {
            ("engineering", "ops"): ActiveSession(
                stream="engineering",
                topic="ops",
                process=None,
                workspace=workspace,
                started_at=0,
                session_id="session-123",
                user_email="requester@example.com",
                trigger_message_id=321,
                trigger_type="mention",
                trigger_ref="321",
            )
        }
        self.init_semaphore = _TimeoutSemaphore()
        self.logger = MagicMock()
        self.client = MagicMock()
        self.bot_user_id = 1
        self.admin_dms: list[str] = []

    def _send_admin_dm(self, content: str) -> None:
        self.admin_dms.append(content)


def test_resume_timeout_uses_configured_seconds_and_closes_log(tmp_path: Path) -> None:
    """Resume timeout returns False without releasing an unacquired semaphore."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log_file = tmp_path / "session.log"
    listener = _FakeListener(workspace)
    opened_log = mock_open()

    with (
        patch("lib.session_resume.load_auth_with_email", return_value=("oauth@example.com", "token")),
        patch("builtins.open", opened_log),
    ):
        result = resume_session(
            listener,
            ("engineering", "ops"),
            "engineering",
            "ops",
            workspace,
            "claude-session-id",
            log_file,
            321,
            None,
            2,
        )

    assert result is False
    assert listener.init_semaphore.timeout == 9
    assert listener.init_semaphore.releases == 0
    opened_log().close.assert_called_once()
    assert len(listener.admin_dms) == 1
    admin_dm = listener.admin_dms[0]
    assert "Timeout: 9s" in admin_dm
    assert "Stream/topic: #engineering > ops" in admin_dm
    assert "Resume attempt: 2" in admin_dm
    assert "Trigger type: mention" in admin_dm
    assert "Trigger ref: 321" in admin_dm
    # Stream notice posted with topic as label
    listener.client.post.assert_called_once()
    channel, thread, content = listener.client.post.call_args[0]
    assert channel == "engineering"
    assert thread == "ops"
    assert "ops" in content
    assert "timed out before starting" in content
    assert ":hourglass:" in content
