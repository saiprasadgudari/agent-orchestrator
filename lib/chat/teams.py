"""Microsoft Teams adapter (Bot Framework + Microsoft Graph).

This is the most involved adapter in the project, and it **cannot run without
an Azure Bot registration** whose messaging endpoint points at the webhook this
adapter exposes. There is no "Socket Mode" equivalent for Teams: the Bot
Framework pushes inbound activities to a public HTTPS endpoint, so the bot only
ever sees messages that are routed to it (a @mention, a 1:1 chat, or a reply in
a conversation the bot is part of). It does not poll for arbitrary history.

What you must set up in Azure before this works:

* Register an **Azure Bot** (multi-tenant or single-tenant) and note its
  Microsoft App ID / client secret. These become ``TEAMS_APP_ID`` and
  ``TEAMS_APP_PASSWORD`` (``TEAMS_TENANT_ID`` for single-tenant bots).
* Enable the **Microsoft Teams** channel on the bot.
* Set the bot's **messaging endpoint** to a publicly reachable URL that
  forwards to ``http://<host>:TEAMS_WEBHOOK_PORT/api/messages`` (e.g. via a
  reverse proxy or a tunnel). The Bot Framework only delivers to HTTPS, so
  TLS termination happens in front of this plain-HTTP listener.
* Grant the app registration **application** Microsoft Graph permissions
  (``User.Read.All``, ``Team.ReadBasic.All``, ``Channel.ReadBasic.All``) and
  admin-consent them, so ``users()`` / ``channels()`` can enumerate via Graph.

Two distinct OAuth tokens are used, both via ``msal``:

* an **app-only Graph token** for ``https://graph.microsoft.com/.default``
  (directory enumeration: users, teams, channels), and
* a **Bot Framework Connector token** for the
  ``https://api.botframework.com/.default`` resource, acquired against the
  ``botframework.com`` tenant authority, used to send activities back through
  the Connector service.

Conversation model: a Teams *conversation* (a channel thread or a chat) maps to
``Message.channel`` (its conversation id); a reply chain maps to ``thread``
(the activity ``replyToId``). Because there is no history API on the Connector,
every inbound and outbound message is mirrored into :mod:`lib.chat.msgcache`,
which backs :meth:`history` and :meth:`message`. Native string ids (users,
teams, channels) are interned to integers via :mod:`lib.chat.idmap`.

Configuration (environment):
    TEAMS_APP_ID        Azure Bot Microsoft App (client) id (required)
    TEAMS_APP_PASSWORD  Azure Bot client secret (required)
    TEAMS_TENANT_ID     Azure AD tenant id for Graph (required for Graph reads;
                        use "common"/"organizations" only for the bot token)
    TEAMS_WEBHOOK_PORT  local port for the /api/messages listener (default 3978)

``msal`` is an optional dependency: ``uv sync --extra teams``.

Limitations
-----------
* The bot only sees messages addressed to it; ``history()`` reflects the local
  ``msgcache`` mirror, not the full Teams conversation.
* The Bot Framework has no general emoji-reaction API, so :meth:`react` /
  :meth:`unreact` are best-effort no-ops (see their docstrings).
* ``threads()`` is derived from cached messages; ``channel_members()`` requires
  Graph permissions and may return ``[]`` without them.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

from lib.chat import idmap, msgcache
from lib.chat.adapter import ChatAdapter
from lib.chat.types import Channel, ChatEvent, Identity, Message, User

# Resource the Bot Framework Connector token is minted for, and the dedicated
# authority used to mint it (Bot Framework lives in its own tenant).
_BOTFRAMEWORK_AUTHORITY = "https://login.microsoftonline.com/botframework.com"
_BOTFRAMEWORK_SCOPE = "https://api.botframework.com/.default"
_GRAPH_SCOPE = "https://graph.microsoft.com/.default"
_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_DEFAULT_PORT = 3978
_HTTP_TIMEOUT = 30


class TeamsAdapter(ChatAdapter):
    """Chat adapter backed by Microsoft Teams (Bot Framework + Graph).

    Requires a live Azure Bot registration whose messaging endpoint forwards to
    this adapter's ``/api/messages`` listener; see the module docstring.
    """

    def __init__(self, config=None) -> None:
        try:
            import msal
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "Teams backend requires msal — install with `uv sync --extra teams`."
            ) from exc

        self._app_id = os.environ.get("TEAMS_APP_ID", "")
        self._app_password = os.environ.get("TEAMS_APP_PASSWORD", "")
        if not self._app_id or not self._app_password:
            raise RuntimeError("TEAMS_APP_ID and TEAMS_APP_PASSWORD must be set.")
        self._tenant_id = os.environ.get("TEAMS_TENANT_ID", "common")
        self._port = int(os.environ.get("TEAMS_WEBHOOK_PORT", _DEFAULT_PORT))

        # Two confidential-client apps: one against the AAD tenant for Graph,
        # one against the Bot Framework tenant for Connector activities.
        self._graph_app = msal.ConfidentialClientApplication(
            client_id=self._app_id,
            client_credential=self._app_password,
            authority=f"https://login.microsoftonline.com/{self._tenant_id}",
        )
        self._bot_app = msal.ConfidentialClientApplication(
            client_id=self._app_id,
            client_credential=self._app_password,
            authority=_BOTFRAMEWORK_AUTHORITY,
        )

        # The bot's own identity is the app id; there is no friendly name until
        # the first activity arrives (the recipient.name on inbound activities).
        self.bot_user_id = idmap.intern("__user__", self._app_id)
        self.bot_name = os.environ.get("CHAT_BOT_NAME", "maestro")
        self.bot_email = f"{self.bot_name}@teams"

        # Proactive-reply routing: channel (conversation id) -> conversation
        # reference (serviceUrl + ids) captured from inbound activities, so
        # post()/dm() can address the Connector without an inbound trigger.
        self._refs: dict[str, dict] = {}
        self._refs_lock = threading.Lock()

    # ── token helpers ───────────────────────────────────────────

    def _acquire(self, app, scope: str) -> str:
        """Acquire an app-only bearer token for *scope*, or raise."""
        result = app.acquire_token_for_client(scopes=[scope])
        token = result.get("access_token") if isinstance(result, dict) else None
        if not token:
            err = result.get("error_description", result) if isinstance(result, dict) else result
            raise RuntimeError(f"Failed to acquire token for {scope}: {err}")
        return token

    def _connector_token(self) -> str:
        return self._acquire(self._bot_app, _BOTFRAMEWORK_SCOPE)

    def _graph_token(self) -> str:
        return self._acquire(self._graph_app, _GRAPH_SCOPE)

    def _graph_get(self, path: str) -> dict:
        """GET a Microsoft Graph collection/resource and return the JSON body."""
        resp = requests.get(
            f"{_GRAPH_BASE}{path}",
            headers={"Authorization": f"Bearer {self._graph_token()}"},
            timeout=_HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    # ── conversation-reference cache ─────────────────────────────

    def _remember_ref(self, activity: dict) -> None:
        conv = activity.get("conversation", {}) or {}
        conv_id = conv.get("id", "")
        if not conv_id:
            return
        with self._refs_lock:
            self._refs[conv_id] = {
                "service_url": activity.get("serviceUrl", ""),
                "conversation_id": conv_id,
            }

    def _ref_for(self, channel: str) -> dict | None:
        with self._refs_lock:
            return self._refs.get(channel)

    # ── inbound activity -> Message ──────────────────────────────

    @staticmethod
    def _is_bot_mentioned(activity: dict, bot_id: str) -> bool:
        """True if the bot appears in the activity's mention entities."""
        for entity in activity.get("entities", []) or []:
            if entity.get("type") != "mention":
                continue
            mentioned = entity.get("mentioned", {}) or {}
            # The Connector encodes the bot's id as the app id (optionally
            # prefixed with "28:" for the Teams channel).
            mid = str(mentioned.get("id", ""))
            if mid == bot_id or mid.endswith(bot_id):
                return True
        return False

    def _cache_inbound(self, activity: dict) -> Message:
        conv = activity.get("conversation", {}) or {}
        sender = activity.get("from", {}) or {}
        conv_id = conv.get("id", "")
        native_id = activity.get("id", "") or f"{conv_id}:{time.time()}"
        sender_native = sender.get("aadObjectId") or sender.get("id", "")
        sender_id = idmap.intern("__user__", sender_native) if sender_native else 0
        mentions = []
        if self._is_bot_mentioned(activity, self._app_id):
            mentions.append(self.bot_user_id)
        return msgcache.store(
            native_id=native_id,
            channel=conv_id,
            thread=activity.get("replyToId", "") or "",
            sender_id=sender_id,
            sender_name=sender.get("name", ""),
            text=activity.get("text", "") or "",
            ts=time.time(),
            channel_id=idmap.intern("__channel__", conv_id) if conv_id else 0,
            mentions=mentions,
        )

    # ── ChatAdapter surface ─────────────────────────────────────

    def identity(self) -> Identity:
        return Identity(user_id=self.bot_user_id, name=self.bot_name, email=self.bot_email)

    def listen(self, on_event: Callable[[ChatEvent], None]) -> None:
        """Run an HTTP server receiving Bot Framework activities at /api/messages.

        Blocks forever. Each inbound ``message`` activity is mirrored into the
        msgcache, its conversation reference is captured for proactive replies,
        and an event is dispatched with ``is_mention`` set from the activity's
        mention entities.
        """
        adapter = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:  # silence stdlib access log
                pass

            def _reply(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                if self.path.rstrip("/") != "/api/messages":
                    self._reply(404)
                    return
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                self._reply(200)  # ack the Connector immediately
                try:
                    activity = json.loads(raw or b"{}")
                except (ValueError, TypeError):
                    return
                if activity.get("type") != "message":
                    return
                try:
                    adapter._handle_activity(activity, on_event)
                except Exception:
                    # A malformed activity must not kill the listener.
                    pass

        server = HTTPServer(("0.0.0.0", self._port), _Handler)
        server.serve_forever()

    def _handle_activity(self, activity: dict, on_event: Callable[[ChatEvent], None]) -> None:
        self._remember_ref(activity)
        sender = activity.get("from", {}) or {}
        sender_native = sender.get("aadObjectId") or sender.get("id", "")
        # Ignore the bot's own echoes.
        if sender_native and idmap.intern("__user__", sender_native) == self.bot_user_id:
            return
        msg = self._cache_inbound(activity)
        on_event(ChatEvent(message=msg, is_mention=self.bot_user_id in msg.mentions))

    def post(self, channel: str, thread: str, text: str) -> int:
        """Send a message via the Connector to *channel* (a conversation id).

        Mirrors the outbound message into the msgcache and returns its int id.
        Requires a previously seen conversation reference for *channel* (the bot
        must have received an activity there first).
        """
        ref = self._ref_for(channel)
        if not ref or not ref.get("service_url"):
            raise RuntimeError(
                f"No known conversation reference for channel {channel!r}; "
                "Teams replies require the bot to have seen the conversation."
            )
        service_url = ref["service_url"].rstrip("/")
        url = f"{service_url}/v3/conversations/{channel}/activities"
        body: dict = {"type": "message", "text": text}
        if thread:
            body["replyToId"] = thread
        native_id = f"out:{channel}:{time.time()}"
        try:
            resp = requests.post(
                url,
                headers={
                    "Authorization": f"Bearer {self._connector_token()}",
                    "Content-Type": "application/json",
                },
                data=json.dumps(body),
                timeout=_HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            posted = resp.json() if resp.content else {}
            native_id = posted.get("id") or native_id
        except Exception:
            # Still mirror the attempt locally so history stays coherent.
            pass
        cached = msgcache.store(
            native_id=native_id,
            channel=channel,
            thread=thread or "",
            sender_id=self.bot_user_id,
            sender_name=self.bot_name,
            sender_email=self.bot_email,
            text=text,
            ts=time.time(),
            channel_id=idmap.intern("__channel__", channel),
        )
        return cached.id

    def dm(self, recipients: list[str] | str, text: str) -> int:
        """Send a 1:1 message to one or more users (by AAD id).

        A 1:1 chat with a user is itself a conversation; we can only reach one
        whose conversation reference the bot has already cached (Teams requires
        either a prior interaction or a ``createConversation`` call against a
        tenant the bot is installed in). Falls back to treating the recipient
        as a known conversation id.
        """
        if isinstance(recipients, str):
            recipients = [recipients]
        last = 0
        for recipient in recipients:
            last = self.post(recipient, "", text)
        return last

    def react(self, message_id: int, emoji: str) -> None:
        """Best-effort no-op: the Bot Framework Connector exposes no general
        reaction API for bots to add reactions to existing messages, so this is
        intentionally a no-op. (A future enhancement could post a lightweight
        follow-up message instead.)
        """
        return None

    def unreact(self, message_id: int, emoji: str) -> None:
        """Best-effort no-op — see :meth:`react`; Teams bots cannot remove
        reactions via the Connector.
        """
        return None

    def history(
        self, channel: str, thread: str | None = None, *, limit: int = 50, after: int | None = None
    ) -> list[Message]:
        """Return cached messages for *channel*/*thread*, oldest first.

        Backed by the local msgcache mirror — the bot only caches messages it
        has seen, not the full Teams conversation (see module limitations).
        """
        return msgcache.recent(channel, thread, limit=limit, after=after)

    def message(self, message_id: int) -> Message | None:
        return msgcache.get(message_id)

    def users(self) -> list[User]:
        """List directory users via Microsoft Graph (``GET /users``).

        Returns ``[]`` if the Graph application permissions are not granted.
        """
        try:
            data = self._graph_get("/users?$top=200")
        except Exception:
            return []
        out = []
        for u in data.get("value", []):
            native = u.get("id", "")
            if not native:
                continue
            out.append(
                User(
                    id=idmap.intern("__user__", native),
                    name=u.get("displayName", "") or u.get("userPrincipalName", ""),
                    email=u.get("mail", "") or u.get("userPrincipalName", ""),
                )
            )
        return out

    def user(self, user_id: int) -> User | None:
        ref = idmap.resolve(user_id)
        native = ref[1] if ref else None
        if not native:
            return None
        try:
            u = self._graph_get(f"/users/{native}")
        except Exception:
            return None
        return User(
            id=user_id,
            name=u.get("displayName", "") or u.get("userPrincipalName", ""),
            email=u.get("mail", "") or u.get("userPrincipalName", ""),
        )

    def channels(self) -> list[Channel]:
        """List channels across joined teams via Microsoft Graph.

        Walks ``GET /teams`` then ``GET /teams/{id}/channels``. Returns ``[]``
        without the requisite Graph application permissions.
        """
        try:
            teams = self._graph_get("/teams?$top=100").get("value", [])
        except Exception:
            return []
        out = []
        for team in teams:
            tid = team.get("id", "")
            if not tid:
                continue
            try:
                chans = self._graph_get(f"/teams/{tid}/channels").get("value", [])
            except Exception:
                continue
            for c in chans:
                cid = c.get("id", "")
                if not cid:
                    continue
                out.append(
                    Channel(
                        id=idmap.intern("__channel__", cid),
                        name=c.get("displayName", "") or cid,
                        private=c.get("membershipType", "standard") == "private",
                    )
                )
        return out

    def channel(self, channel_id: int) -> Channel | None:
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return None
        # Graph addresses channels under their team; without that context we
        # fall back to a best-effort scan of enumerable channels.
        for ch in self.channels():
            if ch.id == channel_id:
                return ch
        return Channel(id=channel_id, name=cid, private=False)

    def threads(self, channel_id: int, *, limit: int = 20) -> list[str]:
        """List recent thread ids seen in a channel, most-recent first.

        Derived from the cached messages for the conversation (no Connector
        history API exists); only threads the bot has observed appear.
        """
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return []
        seen: list[str] = []
        for m in reversed(msgcache.recent(cid, thread=None, limit=200)):
            if m.thread and m.thread not in seen:
                seen.append(m.thread)
            if len(seen) >= limit:
                break
        return seen

    def channel_members(self, channel_id: int) -> list[int]:
        """Return member user ids for a Teams channel via Microsoft Graph.

        Requires ``ChannelMember.Read.All``; returns ``[]`` without it or when
        the owning team cannot be resolved.
        """
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return []
        try:
            teams = self._graph_get("/teams?$top=100").get("value", [])
        except Exception:
            return []
        for team in teams:
            tid = team.get("id", "")
            if not tid:
                continue
            try:
                members = self._graph_get(f"/teams/{tid}/channels/{cid}/members").get("value", [])
            except Exception:
                continue
            ids = [
                idmap.intern("__user__", m["userId"])
                for m in members
                if m.get("userId")
            ]
            if ids:
                return ids
        return []
