"""Telegram adapter.

A :class:`ChatAdapter` over the Telegram Bot API, talked to directly with
``requests`` — no SDK and therefore no extra optional dependency to install.
The bot identifies itself with :func:`getMe`, runs its event loop by
long-polling :func:`getUpdates`, and writes with :func:`sendMessage` /
:func:`setMessageReaction`.

Telegram maps onto the platform-neutral model as follows:

- A *channel* is a Telegram chat id (``str(chat.id)``) — a group, supergroup,
  or private (DM) chat.
- A *thread* is a forum-topic id (``message_thread_id``) inside a supergroup
  with topics enabled, or ``""`` for the chat root.
- A *message* is mirrored into :mod:`lib.chat.msgcache` as it is seen, which
  hands out the integer id the orchestrator uses everywhere and backs
  :meth:`history` / :meth:`message` / :meth:`react`.

Because the Bot API is push-only, this adapter is subject to two structural
limitations:

- **The bot only sees messages addressed to it.** A bot added to a group with
  default (non-privacy-mode) settings receives all messages; with privacy mode
  on (the default for new bots) it only receives commands, replies to its own
  messages, and @mentions. There is *no* general "fetch chat history" API, so
  :meth:`history` and :meth:`message` serve only what the bot has observed and
  mirrored into the cache — never the full backlog.
- **No directory enumeration.** The Bot API cannot list the users, channels, or
  topics a bot belongs to, so :meth:`users`, :meth:`channels`,
  :meth:`channel_members`, and :meth:`threads` return ``[]``. The orchestrator
  treats this as "unknown", not "empty membership".

Configuration (environment):
    TELEGRAM_BOT_TOKEN   Bot token from @BotFather (required).
    TELEGRAM_API_BASE    Override the API root (optional; defaults to
                         ``https://api.telegram.org``). Useful for a local Bot
                         API server.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

from lib.chat import idmap, msgcache
from lib.chat.adapter import ChatAdapter
from lib.chat.types import Channel, ChatEvent, Identity, Message, User

_DEFAULT_API_BASE = "https://api.telegram.org"
_POLL_TIMEOUT = 30  # getUpdates long-poll seconds
_NETWORK_TIMEOUT = _POLL_TIMEOUT + 15  # client-side read timeout, must exceed long-poll


class TelegramAdapter(ChatAdapter):
    """Chat adapter backed by the Telegram Bot API (no SDK)."""

    def __init__(self, config: Any = None) -> None:
        try:
            import requests
        except ImportError as exc:  # pragma: no cover - requests is a core dep
            raise RuntimeError(
                "Telegram backend requires requests — install with `uv sync --extra telegram`."
            ) from exc

        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not set.")

        api_base = os.environ.get("TELEGRAM_API_BASE", _DEFAULT_API_BASE).rstrip("/")
        self._base_url = f"{api_base}/bot{token}"
        self._session = requests.Session()

        me = self._call("getMe")
        native_id = str(me["id"])
        self.bot_user_id = idmap.intern("__user__", native_id)
        self.bot_name = me.get("username") or me.get("first_name") or "maestro"
        self.bot_email = f"{self.bot_name}@telegram"
        self._bot_native_id = native_id
        self._bot_username = me.get("username") or ""

    # ── HTTP helpers ─────────────────────────────────────────────

    def _call(self, method: str, *, timeout: float = _NETWORK_TIMEOUT, **params: Any) -> Any:
        """Invoke a Bot API method, returning its ``result`` payload.

        Raises :class:`RuntimeError` on a transport failure or an ``ok: false``
        response so callers (writes) can swallow it best-effort.
        """
        payload = {k: v for k, v in params.items() if v is not None}
        resp = self._session.post(f"{self._base_url}/{method}", json=payload, timeout=timeout)
        resp.raise_for_status()
        body = resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {body.get('description', body)}")
        return body.get("result")

    # ── Message construction ─────────────────────────────────────

    def _build_message(self, tg_msg: dict) -> Message:
        """Normalize a Telegram message dict and mirror it into the cache."""
        chat = tg_msg.get("chat", {})
        channel = str(chat.get("id", ""))
        thread_id = tg_msg.get("message_thread_id")
        thread = str(thread_id) if thread_id is not None else ""
        sender = tg_msg.get("from", {}) or {}
        sender_native = str(sender["id"]) if "id" in sender else ""
        sender_id = idmap.intern("__user__", sender_native) if sender_native else 0
        sender_name = self._display_name(sender)
        text = tg_msg.get("text") or tg_msg.get("caption") or ""

        mentions: list[int] = []
        if self._is_mention(tg_msg):
            mentions.append(self.bot_user_id)

        cached = msgcache.store(
            native_id=str(tg_msg.get("message_id", "")),
            channel=channel,
            thread=thread,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_email=f"{sender.get('username', sender_native)}@telegram" if sender_native else "",
            text=text,
            ts=float(tg_msg.get("date", time.time())),
            channel_id=idmap.intern("__channel__", channel) if channel else 0,
            mentions=mentions,
        )
        return cached

    @staticmethod
    def _display_name(sender: dict) -> str:
        parts = [sender.get("first_name", ""), sender.get("last_name", "")]
        name = " ".join(p for p in parts if p).strip()
        return name or sender.get("username", "") or str(sender.get("id", ""))

    def _is_mention(self, tg_msg: dict) -> bool:
        """Whether the bot is addressed: an @username mention or a reply to it."""
        text = tg_msg.get("text") or tg_msg.get("caption") or ""
        if self._bot_username and f"@{self._bot_username}" in text:
            return True
        reply_to = tg_msg.get("reply_to_message") or {}
        reply_from = reply_to.get("from") or {}
        return str(reply_from.get("id", "")) == self._bot_native_id

    # ── Identity & event loop ────────────────────────────────────

    def identity(self) -> Identity:
        return Identity(user_id=self.bot_user_id, name=self.bot_name, email=self.bot_email)

    def listen(self, on_event: Callable[[ChatEvent], None]) -> None:
        offset: int | None = None
        while True:
            try:
                updates = self._call(
                    "getUpdates",
                    offset=offset,
                    timeout=_POLL_TIMEOUT,
                    allowed_updates=["message"],
                )
            except Exception:
                # Transport hiccup or transient API error — back off and retry
                # rather than killing the daemon's event loop.
                time.sleep(3)
                continue

            for update in updates or []:
                offset = update["update_id"] + 1
                tg_msg = update.get("message")
                if not tg_msg:
                    continue
                if not (tg_msg.get("text") or tg_msg.get("caption")):
                    continue  # service messages, media without caption, etc.
                try:
                    msg = self._build_message(tg_msg)
                    if msg.sender_id == self.bot_user_id:
                        continue  # ignore our own echoes
                    on_event(ChatEvent(message=msg, is_mention=self.bot_user_id in msg.mentions))
                except Exception:
                    # A single malformed update must not stop the loop.
                    continue

    # ── Writes ───────────────────────────────────────────────────

    def post(self, channel: str, thread: str, text: str) -> int:
        sent = self._call(
            "sendMessage",
            chat_id=channel,
            text=text,
            message_thread_id=int(thread) if thread else None,
        )
        return self._mirror_outgoing(sent, channel, thread)

    def dm(self, recipients: list[str] | str, text: str) -> int:
        if isinstance(recipients, str):
            recipients = [recipients]
        last = 0
        for recipient in recipients:
            sent = self._call("sendMessage", chat_id=recipient, text=text)
            last = self._mirror_outgoing(sent, str(recipient), "")
        return last

    def _mirror_outgoing(self, sent: dict, channel: str, thread: str) -> int:
        """Cache a message the bot just sent and return its int id."""
        cached = msgcache.store(
            native_id=str(sent.get("message_id", "")),
            channel=channel,
            thread=thread,
            sender_id=self.bot_user_id,
            sender_name=self.bot_name,
            sender_email=self.bot_email,
            text=sent.get("text") or sent.get("caption") or "",
            ts=float(sent.get("date", time.time())),
            channel_id=idmap.intern("__channel__", channel) if channel else 0,
        )
        return cached.id

    def react(self, message_id: int, emoji: str) -> None:
        ref = msgcache.native_id(message_id)
        if not ref:
            return
        channel, native = ref
        try:
            self._call(
                "setMessageReaction",
                chat_id=channel,
                message_id=int(native),
                reaction=[{"type": "emoji", "emoji": emoji}],
            )
        except Exception:
            pass

    def unreact(self, message_id: int, emoji: str) -> None:
        # Telegram has no per-emoji removal; setMessageReaction with an empty
        # list clears the bot's reactions on the message.
        ref = msgcache.native_id(message_id)
        if not ref:
            return
        channel, native = ref
        try:
            self._call("setMessageReaction", chat_id=channel, message_id=int(native), reaction=[])
        except Exception:
            pass

    # ── Reads (served from the mirror cache) ─────────────────────

    def history(
        self,
        channel: str,
        thread: str | None = None,
        *,
        limit: int = 50,
        after: int | None = None,
    ) -> list[Message]:
        # Bot API has no history fetch; we can only return what we have observed
        # and mirrored. Returned oldest-first.
        return msgcache.recent(channel, thread, limit=limit, after=after)

    def message(self, message_id: int) -> Message | None:
        return msgcache.get(message_id)

    # ── Directory (not exposed by the Bot API) ───────────────────

    def users(self) -> list[User]:
        # The Bot API cannot enumerate users; the orchestrator resolves senders
        # lazily from observed messages instead.
        return []

    def user(self, user_id: int) -> User | None:
        ref = idmap.resolve(user_id)
        if not ref:
            return None
        _scope, native = ref
        name = self.bot_name if native == self._bot_native_id else native
        return User(id=user_id, name=name)

    def channels(self) -> list[Channel]:
        # The Bot API cannot list the chats a bot belongs to.
        return []

    def channel(self, channel_id: int) -> Channel | None:
        ref = idmap.resolve(channel_id)
        if not ref:
            return None
        _scope, native = ref
        try:
            chat = self._call("getChat", chat_id=native)
        except Exception:
            return Channel(id=channel_id, name=native)
        name = chat.get("title") or chat.get("username") or native
        private = chat.get("type") == "private"
        return Channel(id=channel_id, name=name, private=private)

    def threads(self, channel_id: int, *, limit: int = 20) -> list[str]:
        # Forum topics cannot be enumerated through the Bot API.
        return []

    def channel_members(self, channel_id: int) -> list[int]:
        # The Bot API cannot list chat members (only getChatMemberCount / a
        # single getChatMember by id), so membership is reported as unknown.
        return []
