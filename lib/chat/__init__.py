"""Pluggable chat layer.

A chat platform is integrated by implementing one interface,
:class:`lib.chat.adapter.ChatAdapter`, in terms of the platform-neutral types
in :mod:`lib.chat.types` (channels, threads, messages, users). The orchestrator
depends only on that interface, so platforms are interchangeable:

- :class:`lib.chat.local.LocalAdapter` — zero-dependency SQLite reference
  (the default; runs the whole system end to end with no external service),
- :class:`lib.chat.slack.SlackAdapter` — Slack (Web API + Socket Mode),
- :class:`lib.chat.discord.DiscordAdapter` — Discord (gateway + REST).

A second surface, :mod:`lib.chat.mcp_server`, exposes chat tools to a spawned
agent session over MCP; it talks to the same adapter, so a session can hold a
real conversation on whichever platform is configured.
"""

from __future__ import annotations

import os

from lib.chat.adapter import ChatAdapter
from lib.chat.local import LocalAdapter, format_messages, post_user_message
from lib.chat.types import Channel, ChatEvent, Identity, Message, User


def get_adapter(config=None) -> ChatAdapter:
    """Construct the chat adapter selected by ``config.chat.backend``.

    Falls back to the ``CHAT_BACKEND`` environment variable, then to the local
    reference adapter.
    """
    if config is not None:
        backend_name = getattr(getattr(config, "chat", None), "backend", "local")
    else:
        backend_name = os.environ.get("CHAT_BACKEND", "local")

    if backend_name == "slack":
        from lib.chat.slack import SlackAdapter

        return SlackAdapter(config)
    if backend_name == "discord":
        from lib.chat.discord import DiscordAdapter

        return DiscordAdapter(config)
    if backend_name == "telegram":
        from lib.chat.telegram import TelegramAdapter

        return TelegramAdapter(config)
    if backend_name == "mattermost":
        from lib.chat.mattermost import MattermostAdapter

        return MattermostAdapter(config)
    if backend_name == "teams":
        from lib.chat.teams import TeamsAdapter

        return TeamsAdapter(config)
    if backend_name == "webhook":
        from lib.chat.webhook import WebhookAdapter

        return WebhookAdapter(config)

    bot_name = getattr(config, "name", None) if config is not None else None
    return LocalAdapter(bot_name=bot_name)


# Compatibility alias — the adapter is the chat client the daemon holds.
get_client = get_adapter

__all__ = [
    "Channel",
    "ChatAdapter",
    "ChatEvent",
    "Identity",
    "LocalAdapter",
    "Message",
    "User",
    "format_messages",
    "get_adapter",
    "get_client",
    "post_user_message",
]
