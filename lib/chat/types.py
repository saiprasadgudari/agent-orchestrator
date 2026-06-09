"""Platform-neutral chat domain types.

These are the only shapes the orchestrator knows about. Every adapter
(local, Slack, Discord, …) translates its platform's native objects into
these, so the daemon never sees a platform-specific payload.

A *channel* is a top-level conversation space; a *thread* is an optional
sub-conversation within it (empty string means "the channel root"). Message
ids are integers within the orchestrator; adapters that use string ids
(Slack ``ts``, Discord snowflakes) keep a private bijection to ints so the
rest of the system stays simple.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Coarse permission tiers. Only the guest tier is load-bearing: guests are
# blocked from spawning sessions unless explicitly whitelisted.
ROLE_OWNER = 100
ROLE_MEMBER = 400
ROLE_GUEST = 600


@dataclass(frozen=True)
class Identity:
    """The bot's own identity on the connected platform."""

    user_id: int
    name: str
    email: str


@dataclass(frozen=True)
class User:
    id: int
    name: str
    email: str = ""
    role: int = ROLE_MEMBER


@dataclass(frozen=True)
class Channel:
    id: int
    name: str
    private: bool = False


@dataclass
class Message:
    """A single chat message, normalized across platforms."""

    id: int
    channel: str
    thread: str
    sender_id: int
    sender_name: str
    text: str
    ts: float
    sender_email: str = ""
    channel_id: int = 0
    mentions: list[int] = field(default_factory=list)
    reactions: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class ChatEvent:
    """An inbound event delivered to the listener's event loop."""

    message: Message
    is_mention: bool
