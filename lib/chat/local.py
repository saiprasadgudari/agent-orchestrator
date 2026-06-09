"""Local reference adapter — a zero-dependency :class:`ChatAdapter`.

Backed by the SQLite store in :mod:`lib.chat.backend`, this lets the whole
orchestrator run end to end with no external service: messages, threads,
reactions, and the @mention event loop all work locally. It is the default
adapter and the one the test suite and demos run against.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable

from lib.chat import backend
from lib.chat.adapter import ChatAdapter
from lib.chat.types import Channel, ChatEvent, Identity, Message, User

DEFAULT_BOT_EMAIL = "maestro@local"
DEFAULT_BOT_NAME = "maestro"
_POLL_INTERVAL = 1.0  # event-loop long-poll cadence, seconds


def _to_message(m: dict) -> Message:
    return Message(
        id=m["id"],
        channel=m["channel"],
        thread=m["thread"],
        sender_id=m["sender_id"],
        sender_name=m["sender_full_name"],
        sender_email=m["sender_email"],
        text=m["content"],
        ts=float(m["timestamp"]),
        channel_id=m["channel_id"],
        mentions=m["mentions"],
        reactions=m["reactions"],
    )


class LocalAdapter(ChatAdapter):
    """Chat adapter backed by the local SQLite store."""

    def __init__(self, bot_name: str | None = None, bot_email: str | None = None) -> None:
        backend.init_store()
        self.bot_email = bot_email or os.environ.get("CHAT_BOT_EMAIL", DEFAULT_BOT_EMAIL)
        self.bot_name = bot_name or os.environ.get("CHAT_BOT_NAME", DEFAULT_BOT_NAME)
        self.bot_user_id = backend.ensure_user(self.bot_email, self.bot_name, role=backend.ROLE_OWNER)

    def identity(self) -> Identity:
        return Identity(user_id=self.bot_user_id, name=self.bot_name, email=self.bot_email)

    def listen(self, on_event: Callable[[ChatEvent], None]) -> None:
        last_event_id = backend.max_event_id()
        while True:
            try:
                for evt in backend.events_since(last_event_id):
                    last_event_id = evt["event_id"]
                    msg = _to_message(evt["message"])
                    on_event(ChatEvent(message=msg, is_mention=self.bot_user_id in msg.mentions))
            except Exception:
                # A malformed event must not kill the loop; the listener logs.
                pass
            time.sleep(_POLL_INTERVAL)

    def post(self, channel: str, thread: str, text: str) -> int:
        return backend.add_message(channel, thread, self.bot_email, text, self.bot_name)["id"]

    def dm(self, recipients: list[str] | str, text: str) -> int:
        if isinstance(recipients, str):
            recipients = [recipients]
        last_id = 0
        for recipient in recipients:
            channel = f"dm:{recipient}"
            backend.ensure_channel(channel, invite_only=True)
            last_id = backend.add_message(channel, "", self.bot_email, text, self.bot_name)["id"]
        return last_id

    def react(self, message_id: int, emoji: str) -> None:
        backend.add_reaction(message_id, emoji, self.bot_user_id)

    def unreact(self, message_id: int, emoji: str) -> None:
        backend.remove_reaction(message_id, emoji, self.bot_user_id)

    def history(
        self, channel: str, thread: str | None = None, *, limit: int = 50, after: int | None = None
    ) -> list[Message]:
        if after is not None:
            rows = backend.get_messages(
                channel=channel, thread=thread, anchor=after + 1, num_before=0, num_after=limit
            )
        else:
            anchor = backend.latest_message_id(channel, thread) + 1
            rows = backend.get_messages(
                channel=channel, thread=thread, anchor=anchor, num_before=limit, num_after=0
            )
        return [_to_message(m) for m in rows]

    def message(self, message_id: int) -> Message | None:
        m = backend.get_message(message_id)
        return _to_message(m) if m else None

    def users(self) -> list[User]:
        return [
            User(id=u["user_id"], name=u["full_name"], email=u["email"], role=u["role"])
            for u in backend.list_users()
        ]

    def user(self, user_id: int) -> User | None:
        u = backend.get_user(user_id)
        return User(id=u["user_id"], name=u["full_name"], email=u["email"], role=u["role"]) if u else None

    def channels(self) -> list[Channel]:
        return [
            Channel(id=c["channel_id"], name=c["name"], private=bool(c["invite_only"]))
            for c in backend.list_channels()
            if not c["name"].startswith("dm:")
        ]

    def channel(self, channel_id: int) -> Channel | None:
        c = backend.get_channel(channel_id)
        return Channel(id=c["channel_id"], name=c["name"], private=bool(c["invite_only"])) if c else None

    def threads(self, channel_id: int, *, limit: int = 20) -> list[str]:
        return backend.list_threads(channel_id)[:limit]

    def channel_members(self, channel_id: int) -> list[int]:
        return backend.list_channel_members(channel_id)


def format_messages(messages: list[Message], include_thread: bool = False) -> str:
    """Render messages as tagged lines for inclusion in an agent prompt."""
    lines = []
    for m in messages:
        sender = (m.sender_name or "unknown").replace('"', "&quot;")
        prefix = f"[{m.thread}] " if include_thread else ""
        lines.append(f'{prefix}<msg user="{sender}" id="{m.id}">{m.text}</msg>')
    return "\n".join(lines)


def post_user_message(
    channel: str, thread: str, sender_email: str, text: str, mention_bot: bool = True
) -> Message:
    """Helper for tests/console: post a message as a human user.

    When *mention_bot* is set, the message is flagged as an @mention so the
    listener's event loop spawns a session for it.
    """
    backend.init_store()
    bot_email = os.environ.get("CHAT_BOT_EMAIL", DEFAULT_BOT_EMAIL)
    bot_name = os.environ.get("CHAT_BOT_NAME", DEFAULT_BOT_NAME)
    bot_id = backend.ensure_user(bot_email, bot_name, role=backend.ROLE_OWNER)
    backend.ensure_user(sender_email)
    mentions = [bot_id] if mention_bot else []
    return _to_message(backend.add_message(channel, thread, sender_email, text, mentions=mentions))
