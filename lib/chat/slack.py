"""Slack adapter.

A full :class:`ChatAdapter` over Slack's Web API (`slack_sdk`) for reads and
writes, and Socket Mode for the real-time event loop — so it needs no public
webhook URL. Channels map to Slack conversations; a *thread* is a Slack
``thread_ts`` (the bot replies threaded under the message that mentioned it).

Configuration (environment):
    SLACK_BOT_TOKEN   xoxb-… bot token (chat:write, reactions, history, users)
    SLACK_APP_TOKEN   xapp-… app-level token with connections:write (Socket Mode)

``slack_sdk`` is an optional dependency: ``uv sync --extra slack``.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable

from lib.chat import idmap
from lib.chat.adapter import ChatAdapter
from lib.chat.types import ROLE_GUEST, ROLE_MEMBER, Channel, ChatEvent, Identity, Message, User

_MENTION_RE = re.compile(r"<@([A-Z0-9]+)>")


class SlackAdapter(ChatAdapter):
    """Chat adapter backed by Slack."""

    def __init__(self, config=None) -> None:
        try:
            from slack_sdk import WebClient
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "Slack backend requires slack_sdk — install with `uv sync --extra slack`."
            ) from exc

        bot_token = os.environ.get("SLACK_BOT_TOKEN", "")
        if not bot_token:
            raise RuntimeError("SLACK_BOT_TOKEN is not set.")
        self._web = WebClient(token=bot_token)
        self._app_token = os.environ.get("SLACK_APP_TOKEN", "")

        auth = self._web.auth_test()
        self._slack_user = auth["user_id"]
        self.bot_user_id = idmap.intern("__user__", self._slack_user)
        self.bot_name = auth.get("user", "maestro")
        self.bot_email = f"{self.bot_name}@slack"

        self._chan_by_name: dict[str, str] = {}  # name -> Cxxx
        self._chan_by_id: dict[str, dict] = {}    # Cxxx -> info

    # ── id / name resolution helpers ────────────────────────────

    def _refresh_channels(self) -> None:
        cursor = None
        self._chan_by_name.clear()
        self._chan_by_id.clear()
        while True:
            resp = self._web.conversations_list(
                types="public_channel,private_channel", limit=200, cursor=cursor
            )
            for c in resp["channels"]:
                self._chan_by_name[c["name"]] = c["id"]
                self._chan_by_id[c["id"]] = c
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break

    def _channel_id_for_name(self, name: str) -> str | None:
        if name not in self._chan_by_name:
            self._refresh_channels()
        return self._chan_by_name.get(name)

    def _name_for_channel_id(self, cid: str) -> str:
        if cid not in self._chan_by_id:
            self._refresh_channels()
        info = self._chan_by_id.get(cid, {})
        return info.get("name", cid)

    def _build_message(self, evt: dict) -> Message:
        cid = evt["channel"]
        ts = evt["ts"]
        thread = evt.get("thread_ts") or ts
        text = _MENTION_RE.sub("", evt.get("text", "")).strip()
        sender_slack = evt.get("user", "")
        return Message(
            id=idmap.intern(cid, ts),
            channel=self._name_for_channel_id(cid),
            thread=thread,
            sender_id=idmap.intern("__user__", sender_slack) if sender_slack else 0,
            sender_name=sender_slack,
            text=text,
            ts=float(ts),
            channel_id=idmap.intern("__channel__", cid),
            mentions=[idmap.intern("__user__", u) for u in _MENTION_RE.findall(evt.get("text", ""))],
        )

    # ── ChatAdapter surface ─────────────────────────────────────

    def identity(self) -> Identity:
        return Identity(user_id=self.bot_user_id, name=self.bot_name, email=self.bot_email)

    def listen(self, on_event: Callable[[ChatEvent], None]) -> None:
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.socket_mode.request import SocketModeRequest
        from slack_sdk.socket_mode.response import SocketModeResponse

        if not self._app_token:
            raise RuntimeError("SLACK_APP_TOKEN is required for the event loop (Socket Mode).")
        sm = SocketModeClient(app_token=self._app_token, web_client=self._web)

        def handle(client: SocketModeClient, req: SocketModeRequest) -> None:
            client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
            if req.type != "events_api":
                return
            evt = req.payload.get("event", {})
            if evt.get("type") not in ("message", "app_mention") or evt.get("bot_id"):
                return
            if evt.get("subtype"):  # edits, joins, etc.
                return
            msg = self._build_message(evt)
            if msg.sender_id == self.bot_user_id:
                return
            on_event(ChatEvent(message=msg, is_mention=self.bot_user_id in msg.mentions))

        sm.socket_mode_request_listeners.append(handle)
        sm.connect()
        while True:  # block forever; Socket Mode runs on its own threads
            time.sleep(3600)

    def post(self, channel: str, thread: str, text: str) -> int:
        cid = self._channel_id_for_name(channel) or channel
        resp = self._web.chat_postMessage(channel=cid, text=text, thread_ts=thread or None)
        return idmap.intern(cid, resp["ts"])

    def dm(self, recipients: list[str] | str, text: str) -> int:
        if isinstance(recipients, str):
            recipients = [recipients]
        last = 0
        for r in recipients:
            opened = self._web.conversations_open(users=self._user_id_for(r))
            cid = opened["channel"]["id"]
            resp = self._web.chat_postMessage(channel=cid, text=text)
            last = idmap.intern(cid, resp["ts"])
        return last

    def _user_id_for(self, handle: str) -> str:
        # Accept a Slack user id directly, or look one up by email.
        if handle.startswith("U"):
            return handle
        try:
            return self._web.users_lookupByEmail(email=handle)["user"]["id"]
        except Exception:
            return handle

    def react(self, message_id: int, emoji: str) -> None:
        ref = idmap.resolve(message_id)
        if ref:
            cid, ts = ref
            try:
                self._web.reactions_add(channel=cid, timestamp=ts, name=emoji)
            except Exception:
                pass

    def unreact(self, message_id: int, emoji: str) -> None:
        ref = idmap.resolve(message_id)
        if ref:
            cid, ts = ref
            try:
                self._web.reactions_remove(channel=cid, timestamp=ts, name=emoji)
            except Exception:
                pass

    def history(
        self, channel: str, thread: str | None = None, *, limit: int = 50, after: int | None = None
    ) -> list[Message]:
        cid = self._channel_id_for_name(channel) or channel
        if thread:
            resp = self._web.conversations_replies(channel=cid, ts=thread, limit=limit)
        else:
            resp = self._web.conversations_history(channel=cid, limit=limit)
        msgs = [self._build_message({**m, "channel": cid}) for m in reversed(resp.get("messages", []))]
        if after is not None:
            msgs = [m for m in msgs if m.id > after]
        return msgs

    def message(self, message_id: int) -> Message | None:
        ref = idmap.resolve(message_id)
        if not ref:
            return None
        cid, ts = ref
        resp = self._web.conversations_history(channel=cid, latest=ts, inclusive=True, limit=1)
        msgs = resp.get("messages", [])
        return self._build_message({**msgs[0], "channel": cid}) if msgs else None

    def users(self) -> list[User]:
        out = []
        for m in self._web.users_list()["members"]:
            if m.get("deleted") or m.get("is_bot"):
                continue
            out.append(
                User(
                    id=idmap.intern("__user__", m["id"]),
                    name=m.get("real_name", m.get("name", "")),
                    email=m.get("profile", {}).get("email", ""),
                    role=ROLE_GUEST if m.get("is_restricted") else ROLE_MEMBER,
                )
            )
        return out

    def user(self, user_id: int) -> User | None:
        ref = idmap.resolve(user_id)
        slack_id = ref[1] if ref else None
        if not slack_id:
            return None
        m = self._web.users_info(user=slack_id)["user"]
        return User(
            id=user_id,
            name=m.get("real_name", m.get("name", "")),
            email=m.get("profile", {}).get("email", ""),
            role=ROLE_GUEST if m.get("is_restricted") else ROLE_MEMBER,
        )

    def channels(self) -> list[Channel]:
        self._refresh_channels()
        return [
            Channel(id=idmap.intern("__channel__", c["id"]), name=c["name"], private=c.get("is_private", False))
            for c in self._chan_by_id.values()
        ]

    def channel(self, channel_id: int) -> Channel | None:
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return None
        info = self._web.conversations_info(channel=cid)["channel"]
        return Channel(id=channel_id, name=info["name"], private=info.get("is_private", False))

    def threads(self, channel_id: int, *, limit: int = 20) -> list[str]:
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return []
        resp = self._web.conversations_history(channel=cid, limit=limit)
        return [m["ts"] for m in resp.get("messages", []) if m.get("reply_count")]

    def channel_members(self, channel_id: int) -> list[int]:
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return []
        members = self._web.conversations_members(channel=cid).get("members", [])
        return [idmap.intern("__user__", u) for u in members]
