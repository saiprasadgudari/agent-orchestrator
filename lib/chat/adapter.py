"""The ``ChatAdapter`` interface.

A chat platform is integrated by implementing this one abstract class. The
orchestrator (listener, session tooling, dashboard) depends only on this
surface — never on a platform SDK directly — so Slack, Discord, a local
backend, or anything else are interchangeable behind it.

Implementations live alongside this module: :class:`lib.chat.local.LocalAdapter`
(the zero-dependency SQLite reference), :class:`lib.chat.slack.SlackAdapter`,
and :class:`lib.chat.discord.DiscordAdapter`. Select one with
:func:`lib.chat.get_adapter`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable

from lib.chat.types import ROLE_MEMBER, Channel, ChatEvent, Identity, Message, User


class ChatAdapter(ABC):
    """Abstract chat-platform adapter.

    Every method works in terms of the platform-neutral types in
    :mod:`lib.chat.types`. Message ids are integers; channels and threads are
    addressed by name (``thread`` is ``""`` for the channel root).
    """

    # ── Identity & event loop ───────────────────────────────────

    @abstractmethod
    def identity(self) -> Identity:
        """Return the bot's own identity on the platform."""

    @abstractmethod
    def listen(self, on_event: Callable[[ChatEvent], None]) -> None:
        """Block forever, invoking *on_event* for each inbound message.

        Implementations set ``ChatEvent.is_mention`` when the message targets
        the bot — the listener only spawns sessions for mentions.
        """

    # ── Writes ──────────────────────────────────────────────────

    @abstractmethod
    def post(self, channel: str, thread: str, text: str) -> int:
        """Post *text* to *channel*/*thread*. Returns the new message id."""

    @abstractmethod
    def dm(self, recipients: list[str] | str, text: str) -> int:
        """Send a direct message to one or more users (by email or handle)."""

    @abstractmethod
    def react(self, message_id: int, emoji: str) -> None:
        """Add an emoji reaction to a message (best-effort)."""

    @abstractmethod
    def unreact(self, message_id: int, emoji: str) -> None:
        """Remove a previously added reaction (best-effort)."""

    # ── Reads ───────────────────────────────────────────────────

    @abstractmethod
    def history(
        self,
        channel: str,
        thread: str | None = None,
        *,
        limit: int = 50,
        after: int | None = None,
    ) -> list[Message]:
        """Return recent messages in *channel*/*thread*, oldest first.

        *after* bounds the window to messages with an id greater than it
        (used by the background poller); *limit* caps the count.
        """

    @abstractmethod
    def message(self, message_id: int) -> Message | None:
        """Fetch a single message by id, or ``None`` if it is gone."""

    @abstractmethod
    def users(self) -> list[User]:
        """List known users."""

    @abstractmethod
    def user(self, user_id: int) -> User | None:
        """Fetch a single user by id."""

    @abstractmethod
    def channels(self) -> list[Channel]:
        """List visible (non-DM) channels."""

    @abstractmethod
    def channel(self, channel_id: int) -> Channel | None:
        """Fetch a single channel by id."""

    @abstractmethod
    def threads(self, channel_id: int, *, limit: int = 20) -> list[str]:
        """List recent thread names in a channel, most-recent first."""

    @abstractmethod
    def channel_members(self, channel_id: int) -> list[int]:
        """Return the user ids subscribed to a channel."""

    # ── Access control (overridable; permissive defaults) ───────

    def is_channel_private(self, channel_id: int) -> bool:
        """Whether a channel is private. Defaults to public."""
        ch = self.channel(channel_id)
        return bool(ch and ch.private)

    def user_role(self, user_id: int) -> int:
        """Coarse permission tier for a user. Defaults to member."""
        u = self.user(user_id)
        return u.role if u else ROLE_MEMBER
