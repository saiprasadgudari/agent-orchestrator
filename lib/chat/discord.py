"""Discord adapter.

A full :class:`ChatAdapter` over ``discord.py``. Discord's client is
asyncio-based while the orchestrator is threaded, so the gateway client runs
in a dedicated event-loop thread and every synchronous adapter method bridges
into it with ``run_coroutine_threadsafe``. Discord text channels map to
channels; Discord threads map to threads (the bot replies in a thread off the
message that mentioned it).

Configuration (environment):
    DISCORD_BOT_TOKEN   bot token (needs the Message Content privileged intent)

``discord.py`` is an optional dependency: ``uv sync --extra discord``.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Callable

from lib.chat import idmap
from lib.chat.adapter import ChatAdapter
from lib.chat.types import Channel, ChatEvent, Identity, Message, User

_READY_TIMEOUT = 30.0
_CALL_TIMEOUT = 30.0


class DiscordAdapter(ChatAdapter):
    """Chat adapter backed by Discord."""

    def __init__(self, config=None) -> None:
        try:
            import discord
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "Discord backend requires discord.py — install with `uv sync --extra discord`."
            ) from exc

        token = os.environ.get("DISCORD_BOT_TOKEN", "")
        if not token:
            raise RuntimeError("DISCORD_BOT_TOKEN is not set.")

        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        self._discord = discord
        self._client = discord.Client(intents=intents)
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._on_event: Callable[[ChatEvent], None] | None = None

        @self._client.event
        async def on_ready() -> None:
            self._ready.set()

        @self._client.event
        async def on_message(message) -> None:
            if message.author == self._client.user or self._on_event is None:
                return
            ev = self._to_event(message)
            self._on_event(ev)

        threading.Thread(target=self._run_loop, args=(token,), daemon=True, name="discord-gw").start()
        if not self._ready.wait(timeout=_READY_TIMEOUT):
            raise RuntimeError("Discord client failed to become ready.")

        me = self._client.user
        self.bot_user_id = idmap.intern("__user__", str(me.id))
        self.bot_name = me.name
        self.bot_email = f"{me.name}@discord"

    def _run_loop(self, token: str) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._client.start(token))

    def _call(self, coro):
        """Run *coro* on the gateway loop and block for its result."""
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=_CALL_TIMEOUT)

    # ── translation ─────────────────────────────────────────────

    def _to_event(self, message) -> ChatEvent:
        is_thread = isinstance(message.channel, self._discord.Thread)
        parent = message.channel.parent if is_thread else message.channel
        channel_name = getattr(parent, "name", str(parent.id))
        thread = str(message.channel.id) if is_thread else ""
        mentions = [idmap.intern("__user__", str(u.id)) for u in message.mentions]
        msg = Message(
            id=idmap.intern(str(message.channel.id), str(message.id)),
            channel=channel_name,
            thread=thread,
            sender_id=idmap.intern("__user__", str(message.author.id)),
            sender_name=message.author.display_name,
            text=message.clean_content,
            ts=message.created_at.timestamp(),
            channel_id=idmap.intern("__channel__", str(parent.id)),
            mentions=mentions,
        )
        return ChatEvent(message=msg, is_mention=self._client.user in message.mentions)

    async def _resolve_channel(self, name: str):
        for guild in self._client.guilds:
            for ch in guild.text_channels:
                if ch.name == name or str(ch.id) == name:
                    return ch
        return None

    # ── ChatAdapter surface ─────────────────────────────────────

    def identity(self) -> Identity:
        return Identity(user_id=self.bot_user_id, name=self.bot_name, email=self.bot_email)

    def listen(self, on_event: Callable[[ChatEvent], None]) -> None:
        self._on_event = on_event
        threading.Event().wait()  # gateway runs on its own thread; block here

    def post(self, channel: str, thread: str, text: str) -> int:
        async def _post():
            target = self._client.get_channel(int(thread)) if thread.isdigit() else None
            if target is None:
                target = await self._resolve_channel(channel)
            sent = await target.send(text)
            return idmap.intern(str(sent.channel.id), str(sent.id))

        return self._call(_post())

    def dm(self, recipients: list[str] | str, text: str) -> int:
        if isinstance(recipients, str):
            recipients = [recipients]

        async def _dm(handle: str):
            user = await self._client.fetch_user(int(handle)) if handle.isdigit() else None
            if user is None:
                return 0
            sent = await user.send(text)
            return idmap.intern(str(sent.channel.id), str(sent.id))

        last = 0
        for r in recipients:
            last = self._call(_dm(r))
        return last

    def react(self, message_id: int, emoji: str) -> None:
        ref = idmap.resolve(message_id)
        if not ref:
            return

        async def _react():
            channel = self._client.get_channel(int(ref[0]))
            if channel:
                msg = await channel.fetch_message(int(ref[1]))
                await msg.add_reaction(emoji)

        try:
            self._call(_react())
        except Exception:
            pass

    def unreact(self, message_id: int, emoji: str) -> None:
        ref = idmap.resolve(message_id)
        if not ref:
            return

        async def _unreact():
            channel = self._client.get_channel(int(ref[0]))
            if channel:
                msg = await channel.fetch_message(int(ref[1]))
                await msg.remove_reaction(emoji, self._client.user)

        try:
            self._call(_unreact())
        except Exception:
            pass

    def history(
        self, channel: str, thread: str | None = None, *, limit: int = 50, after: int | None = None
    ) -> list[Message]:
        async def _history():
            target = self._client.get_channel(int(thread)) if thread and thread.isdigit() else None
            if target is None:
                target = await self._resolve_channel(channel)
            if target is None:
                return []
            out = [self._to_event(m).message async for m in target.history(limit=limit)]
            out.reverse()
            return out

        msgs = self._call(_history())
        return [m for m in msgs if after is None or m.id > after]

    def message(self, message_id: int) -> Message | None:
        ref = idmap.resolve(message_id)
        if not ref:
            return None

        async def _fetch():
            channel = self._client.get_channel(int(ref[0]))
            if not channel:
                return None
            return await channel.fetch_message(int(ref[1]))

        m = self._call(_fetch())
        return self._to_event(m).message if m else None

    def users(self) -> list[User]:
        out: list[User] = []
        for guild in self._client.guilds:
            for m in guild.members:
                if m.bot:
                    continue
                out.append(User(id=idmap.intern("__user__", str(m.id)), name=m.display_name))
        return out

    def user(self, user_id: int) -> User | None:
        ref = idmap.resolve(user_id)
        if not ref:
            return None

        async def _fetch():
            return await self._client.fetch_user(int(ref[1]))

        u = self._call(_fetch())
        return User(id=user_id, name=u.name) if u else None

    def channels(self) -> list[Channel]:
        out: list[Channel] = []
        for guild in self._client.guilds:
            for ch in guild.text_channels:
                out.append(Channel(id=idmap.intern("__channel__", str(ch.id)), name=ch.name))
        return out

    def channel(self, channel_id: int) -> Channel | None:
        ref = idmap.resolve(channel_id)
        if not ref:
            return None
        ch = self._client.get_channel(int(ref[1]))
        return Channel(id=channel_id, name=ch.name) if ch else None

    def threads(self, channel_id: int, *, limit: int = 20) -> list[str]:
        ref = idmap.resolve(channel_id)
        if not ref:
            return []
        ch = self._client.get_channel(int(ref[1]))
        return [str(t.id) for t in getattr(ch, "threads", [])][:limit] if ch else []

    def channel_members(self, channel_id: int) -> list[int]:
        ref = idmap.resolve(channel_id)
        if not ref:
            return []
        ch = self._client.get_channel(int(ref[1]))
        return [idmap.intern("__user__", str(m.id)) for m in getattr(ch, "members", [])] if ch else []
