"""Generic webhook adapter — a platform-agnostic :class:`ChatAdapter`.

Lets *any* system integrate with the orchestrator without a vendor SDK: the
adapter runs a tiny :mod:`http.server` to receive inbound messages as JSON and
``POST`` s replies back to a configured outbound URL. Inbound is HTTP, outbound
is HTTP, and nothing platform-specific leaks in between — a thin shim on the
caller's side (curl, a serverless function, a chatbot bridge) is all it takes.

This is a *push-only* integration: the bot only ever sees messages that the
external system chooses to deliver to ``POST /inbound`` (typically the ones
addressed to it), and there is no API to fetch arbitrary channel history. Every
message the adapter sees — inbound *and* outbound — is therefore mirrored into
:mod:`lib.chat.msgcache` so :meth:`history`, :meth:`message`, and
:meth:`react` keep working across the listener and per-session MCP processes.
Because of this, :meth:`users`, :meth:`channels`, and :meth:`threads` only know
about whoever and whatever has appeared in cached traffic; there is no global
directory to enumerate.

Configuration (environment):
    WEBHOOK_LISTEN_HOST   interface for the inbound HTTP server (default 127.0.0.1)
    WEBHOOK_LISTEN_PORT   port for the inbound HTTP server (default 8200)
    WEBHOOK_OUTBOUND_URL  URL replies/reactions are POSTed to (required for writes)
    WEBHOOK_BOT_NAME      the bot's display name (default "maestro")
    WEBHOOK_SECRET        optional shared secret; when set, inbound requests must
                          carry a matching ``X-Webhook-Secret`` header or are 401'd

Inbound request body (``POST /inbound``, JSON)::

    {
        "channel":    "general",          # required: conversation space
        "thread":     "",                 # optional: sub-thread, "" = channel root
        "message_id": "abc123",           # optional: caller's native id (synthesized if absent)
        "user_id":    "u-42",             # optional: caller's native user id
        "user_name":  "Ada",              # optional: display name
        "user_email": "ada@example.com",  # optional
        "text":       "@maestro ping",    # required: message body
        "mention":    true                # optional: is the bot addressed? (default true)
    }

Outbound request bodies (``POST`` to ``WEBHOOK_OUTBOUND_URL``, JSON) carry a
``type`` discriminator: ``"message"``, ``"dm"``, ``"react"``, or ``"unreact"``.

This adapter needs no third-party SDK: the inbound server is pure stdlib and
the outbound side uses ``requests`` (already a base dependency). It is fully
runnable and unit-testable locally with no external service.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from lib.chat import idmap, msgcache
from lib.chat.adapter import ChatAdapter
from lib.chat.types import Channel, ChatEvent, Identity, Message, User

DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 8200
DEFAULT_BOT_NAME = "maestro"
_OUTBOUND_TIMEOUT = (3.05, 10)  # (connect, read) seconds for requests


class WebhookAdapter(ChatAdapter):
    """Chat adapter backed by inbound/outbound HTTP webhooks (no vendor SDK)."""

    def __init__(self, config: Any = None) -> None:
        # ``requests`` is a base dependency, but import it lazily so this module
        # imports cleanly even in a stripped-down environment; the error names
        # the package to install if it is somehow missing.
        try:
            import requests  # noqa: F401
        except ImportError as exc:  # pragma: no cover - base dependency
            raise RuntimeError(
                "Webhook backend requires the `requests` package — "
                "install with `uv sync` (it is a base dependency)."
            ) from exc

        self._listen_host = os.environ.get("WEBHOOK_LISTEN_HOST", DEFAULT_LISTEN_HOST)
        self._listen_port = int(os.environ.get("WEBHOOK_LISTEN_PORT", DEFAULT_LISTEN_PORT))
        self._outbound_url = os.environ.get("WEBHOOK_OUTBOUND_URL", "")
        self._secret = os.environ.get("WEBHOOK_SECRET", "")

        self.bot_name = os.environ.get("WEBHOOK_BOT_NAME", DEFAULT_BOT_NAME)
        self.bot_email = f"{self.bot_name}@webhook"
        self.bot_user_id = idmap.intern("__user__", "bot")

    # ── Identity & event loop ───────────────────────────────────

    def identity(self) -> Identity:
        return Identity(user_id=self.bot_user_id, name=self.bot_name, email=self.bot_email)

    def listen(self, on_event: Callable[[ChatEvent], None]) -> None:
        """Serve ``POST /inbound`` forever, dispatching each message to *on_event*.

        Blocks in ``serve_forever()``. Each accepted request is mirrored into
        :mod:`lib.chat.msgcache` (so it becomes addressable history) and turned
        into a :class:`~lib.chat.types.ChatEvent`; ``is_mention`` reflects the
        request's ``mention`` flag (default ``True``).
        """
        adapter = self

        class _InboundHandler(BaseHTTPRequestHandler):
            # Quiet by default; the listener owns logging.
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _reply(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # BaseHTTPRequestHandler dispatch hook
                if self.path.rstrip("/") != "/inbound":
                    self._reply(404, {"error": "not found"})
                    return
                if adapter._secret and self.headers.get("X-Webhook-Secret", "") != adapter._secret:
                    self._reply(401, {"error": "bad secret"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    raw = self.rfile.read(length) if length else b"{}"
                    data = json.loads(raw.decode("utf-8") or "{}")
                except (ValueError, UnicodeDecodeError):
                    self._reply(400, {"error": "invalid JSON"})
                    return

                try:
                    msg, is_mention = adapter._ingest(data)
                except Exception:  # pragma: no cover - defensive
                    self._reply(400, {"error": "could not build message"})
                    return

                self._reply(200, {"ok": True, "message_id": msg.id})
                # Dispatch after responding so a slow session never blocks the ACK.
                try:
                    on_event(ChatEvent(message=msg, is_mention=is_mention))
                except Exception:
                    # A failing handler must not crash the HTTP server.
                    pass

        server = HTTPServer((self._listen_host, self._listen_port), _InboundHandler)
        server.serve_forever()

    def _ingest(self, data: dict) -> tuple[Message, bool]:
        """Mirror an inbound payload into the cache; return ``(message, is_mention)``."""
        channel = str(data.get("channel", "") or "")
        thread = str(data.get("thread", "") or "")
        text = str(data.get("text", "") or "")
        user_native = str(data.get("user_id", "") or "")
        native_id = str(data.get("message_id") or f"in-{time.time_ns()}")
        is_mention = bool(data.get("mention", True))

        sender_id = idmap.intern("__user__", user_native) if user_native else 0
        mentions = [self.bot_user_id] if is_mention else []
        msg = msgcache.store(
            native_id=native_id,
            channel=channel,
            thread=thread,
            channel_id=idmap.intern("__channel__", channel) if channel else 0,
            sender_id=sender_id,
            sender_name=str(data.get("user_name", "") or ""),
            sender_email=str(data.get("user_email", "") or ""),
            text=text,
            ts=time.time(),
            mentions=mentions,
        )
        return msg, is_mention

    # ── Writes ──────────────────────────────────────────────────

    def _post_outbound(self, payload: dict) -> None:
        """POST *payload* to the configured outbound URL (best-effort)."""
        import requests

        if not self._outbound_url:
            return
        headers = {"Content-Type": "application/json"}
        if self._secret:
            headers["X-Webhook-Secret"] = self._secret
        requests.post(
            self._outbound_url, json=payload, headers=headers, timeout=_OUTBOUND_TIMEOUT
        )

    def post(self, channel: str, thread: str, text: str) -> int:
        """POST a ``message`` outbound and mirror it into the cache; return its id."""
        self._post_outbound(
            {"type": "message", "channel": channel, "thread": thread, "text": text}
        )
        msg = msgcache.store(
            native_id=f"out-{time.time_ns()}",
            channel=channel,
            thread=thread,
            channel_id=idmap.intern("__channel__", channel) if channel else 0,
            sender_id=self.bot_user_id,
            sender_name=self.bot_name,
            sender_email=self.bot_email,
            text=text,
            ts=time.time(),
        )
        return msg.id

    def dm(self, recipients: list[str] | str, text: str) -> int:
        """POST a ``dm`` outbound to one or more recipients; mirror and return its id."""
        to = [recipients] if isinstance(recipients, str) else list(recipients)
        self._post_outbound({"type": "dm", "to": to, "text": text})
        channel = f"dm:{to[0]}" if to else "dm:"
        msg = msgcache.store(
            native_id=f"dm-{time.time_ns()}",
            channel=channel,
            thread="",
            sender_id=self.bot_user_id,
            sender_name=self.bot_name,
            sender_email=self.bot_email,
            text=text,
            ts=time.time(),
        )
        return msg.id

    def react(self, message_id: int, emoji: str) -> None:
        ref = msgcache.native_id(message_id)
        if not ref:
            return
        try:
            self._post_outbound({"type": "react", "message_id": ref[1], "emoji": emoji})
        except Exception:
            pass

    def unreact(self, message_id: int, emoji: str) -> None:
        ref = msgcache.native_id(message_id)
        if not ref:
            return
        try:
            self._post_outbound({"type": "unreact", "message_id": ref[1], "emoji": emoji})
        except Exception:
            pass

    # ── Reads (served from the mirror cache) ────────────────────

    def history(
        self, channel: str, thread: str | None = None, *, limit: int = 50, after: int | None = None
    ) -> list[Message]:
        return msgcache.recent(channel, thread, limit=limit, after=after)

    def message(self, message_id: int) -> Message | None:
        return msgcache.get(message_id)

    def users(self) -> list[User]:
        """Distinct senders seen in cached traffic (no global directory exists)."""
        seen: dict[int, User] = {}
        for ch in self._cached_channels():
            for m in msgcache.recent(ch, thread=None, limit=1000):
                if m.sender_id and m.sender_id not in seen:
                    seen[m.sender_id] = User(
                        id=m.sender_id, name=m.sender_name, email=m.sender_email
                    )
        return list(seen.values())

    def user(self, user_id: int) -> User | None:
        for u in self.users():
            if u.id == user_id:
                return u
        return None

    def channels(self) -> list[Channel]:
        """Distinct non-DM channels seen in cached traffic."""
        return [
            Channel(id=idmap.intern("__channel__", name), name=name)
            for name in self._cached_channels()
            if not name.startswith("dm:")
        ]

    def channel(self, channel_id: int) -> Channel | None:
        ref = idmap.resolve(channel_id)
        if not ref:
            return None
        name = ref[1]
        return Channel(id=channel_id, name=name) if name in self._cached_channels() else None

    def threads(self, channel_id: int, *, limit: int = 20) -> list[str]:
        ref = idmap.resolve(channel_id)
        if not ref:
            return []
        seen: list[str] = []
        for m in reversed(msgcache.recent(ref[1], thread=None, limit=1000)):
            if m.thread and m.thread not in seen:
                seen.append(m.thread)
            if len(seen) >= limit:
                break
        return seen

    def channel_members(self, channel_id: int) -> list[int]:
        ref = idmap.resolve(channel_id)
        if not ref:
            return []
        members: list[int] = []
        for m in msgcache.recent(ref[1], thread=None, limit=1000):
            if m.sender_id and m.sender_id not in members:
                members.append(m.sender_id)
        return members

    # ── Internal helpers ────────────────────────────────────────

    def _cached_channels(self) -> list[str]:
        """Distinct channel names that have appeared in the mirror cache."""
        conn = msgcache._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT channel FROM cached_messages ORDER BY channel"
            ).fetchall()
            return [r["channel"] for r in rows]
        finally:
            conn.close()
