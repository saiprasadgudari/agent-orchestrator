"""Mattermost adapter.

A full :class:`ChatAdapter` over the Mattermost REST v4 API (via ``requests``)
for reads and writes, with the real-time event loop riding Mattermost's
WebSocket events API (via ``websocket-client``). Channels map to Mattermost
channels; a *thread* is a Mattermost ``root_id`` (the bot replies threaded
under the post that mentioned it). The bot authenticates as a bot account with
a personal access / bot token sent as ``Authorization: Bearer <token>``.

The mapping is nearly one-to-one with the orchestrator's model. Mattermost
exposes full history, user, channel, and membership APIs, so this adapter uses
:mod:`lib.chat.idmap` for stable integer ids (like the Slack adapter) rather
than the push-only message cache.

Configuration (environment):
    MATTERMOST_URL     base server URL, e.g. ``https://mm.example.com``
    MATTERMOST_TOKEN   bot token (sent as ``Authorization: Bearer <token>``)

Both ``requests`` and ``websocket-client`` are optional dependencies:
``uv sync --extra mattermost``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any

from lib.chat import idmap
from lib.chat.adapter import ChatAdapter
from lib.chat.types import Channel, ChatEvent, Identity, Message, User

_API = "/api/v4"
_PAGE = 200  # max page size Mattermost accepts for list endpoints


class MattermostAdapter(ChatAdapter):
    """Chat adapter backed by Mattermost (REST v4 + WebSocket events)."""

    def __init__(self, config: Any = None) -> None:
        try:
            import requests
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "Mattermost backend requires requests and websocket-client — "
                "install with `uv sync --extra mattermost`."
            ) from exc

        self._requests = requests
        self._base = os.environ.get("MATTERMOST_URL", "").rstrip("/")
        if not self._base:
            raise RuntimeError("MATTERMOST_URL is not set.")
        self._token = os.environ.get("MATTERMOST_TOKEN", "")
        if not self._token:
            raise RuntimeError("MATTERMOST_TOKEN is not set.")

        self._session = requests.Session()
        self._session.headers.update({"Authorization": f"Bearer {self._token}"})

        me = self._get("/users/me")
        self._mm_user = me["id"]
        self.bot_user_id = idmap.intern("__user__", self._mm_user)
        self.bot_name = me.get("username", "maestro")
        self.bot_email = me.get("email", f"{self.bot_name}@mattermost")

    # ── HTTP helpers ────────────────────────────────────────────

    def _url(self, path: str) -> str:
        return f"{self._base}{_API}{path}"

    def _get(self, path: str, **params: Any) -> Any:
        resp = self._session.get(self._url(path), params=params or None, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, body: Any) -> Any:
        resp = self._session.post(self._url(path), json=body, timeout=30)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def _delete(self, path: str) -> None:
        resp = self._session.delete(self._url(path), timeout=30)
        resp.raise_for_status()

    # ── message construction ────────────────────────────────────

    def _build_post(self, post: dict, *, mentions: list[str] | None = None) -> Message:
        cid = post.get("channel_id", "")
        text = post.get("message", "")
        sender = post.get("user_id", "")
        mention_ids = [idmap.intern("__user__", u) for u in (mentions or [])]
        return Message(
            id=idmap.intern(cid, post["id"]),
            channel=cid,
            thread=post.get("root_id") or "",
            sender_id=idmap.intern("__user__", sender) if sender else 0,
            sender_name=self._username(sender) if sender else "",
            text=text,
            ts=float(post.get("create_at", 0)) / 1000.0,
            channel_id=idmap.intern("__channel__", cid) if cid else 0,
            mentions=mention_ids,
        )

    def _username(self, mm_user_id: str) -> str:
        if not mm_user_id:
            return ""
        try:
            return self._get(f"/users/{mm_user_id}").get("username", mm_user_id)
        except Exception:
            return mm_user_id

    def _is_mention(self, post: dict, mentions: list[str]) -> bool:
        if self._mm_user in mentions:
            return True
        return f"@{self.bot_name}" in post.get("message", "")

    # ── ChatAdapter surface ─────────────────────────────────────

    def identity(self) -> Identity:
        return Identity(user_id=self.bot_user_id, name=self.bot_name, email=self.bot_email)

    def listen(self, on_event: Callable[[ChatEvent], None]) -> None:
        try:
            import websocket
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "Mattermost event loop requires websocket-client — "
                "install with `uv sync --extra mattermost`."
            ) from exc

        ws_url = self._base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        ws_url = f"{ws_url}{_API}/websocket"

        while True:  # reconnect forever; a dropped socket must not stop the bot
            ws = websocket.create_connection(ws_url, timeout=60)
            try:
                ws.send(
                    json.dumps(
                        {
                            "seq": 1,
                            "action": "authentication_challenge",
                            "data": {"token": self._token},
                        }
                    )
                )
                while True:
                    raw = ws.recv()
                    if not raw:
                        break
                    try:
                        evt = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if evt.get("event") != "posted":
                        continue
                    data = evt.get("data", {})
                    try:
                        post = json.loads(data["post"])
                    except (KeyError, ValueError, TypeError):
                        continue
                    mentions = self._parse_mentions(data.get("mentions"))
                    msg = self._build_post(post, mentions=mentions)
                    if msg.sender_id == self.bot_user_id:
                        continue
                    on_event(
                        ChatEvent(message=msg, is_mention=self._is_mention(post, mentions))
                    )
            except Exception:
                # Network/parse hiccup: drop the socket and reconnect.
                pass
            finally:
                try:
                    ws.close()
                except Exception:
                    pass

    @staticmethod
    def _parse_mentions(raw: Any) -> list[str]:
        """Normalize the ``mentions`` field of a ``posted`` event.

        Mattermost sends it as a JSON-encoded string array of user ids.
        """
        if raw is None:
            return []
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                return []
        return [str(u) for u in raw] if isinstance(raw, list) else []

    def post(self, channel: str, thread: str, text: str) -> int:
        body = {"channel_id": channel, "message": text}
        if thread:
            body["root_id"] = thread
        created = self._post("/posts", body)
        return idmap.intern(channel, created["id"])

    def dm(self, recipients: list[str] | str, text: str) -> int:
        if isinstance(recipients, str):
            recipients = [recipients]
        last = 0
        for r in recipients:
            user_id = self._user_id_for(r)
            channel = self._post("/channels/direct", [self._mm_user, user_id])
            cid = channel["id"]
            created = self._post("/posts", {"channel_id": cid, "message": text})
            last = idmap.intern(cid, created["id"])
        return last

    def _user_id_for(self, handle: str) -> str:
        """Resolve a handle (Mattermost user id, ``@username``, or email)."""
        handle = handle.lstrip("@")
        if "@" in handle:
            try:
                return self._get(f"/users/email/{handle}")["id"]
            except Exception:
                pass
        try:
            return self._get(f"/users/username/{handle}")["id"]
        except Exception:
            return handle

    def react(self, message_id: int, emoji: str) -> None:
        ref = idmap.resolve(message_id)
        if not ref:
            return
        _channel, post_id = ref
        try:
            self._post(
                "/reactions",
                {"user_id": self._mm_user, "post_id": post_id, "emoji_name": emoji},
            )
        except Exception:
            pass

    def unreact(self, message_id: int, emoji: str) -> None:
        ref = idmap.resolve(message_id)
        if not ref:
            return
        _channel, post_id = ref
        try:
            self._delete(f"/users/{self._mm_user}/posts/{post_id}/reactions/{emoji}")
        except Exception:
            pass

    def history(
        self, channel: str, thread: str | None = None, *, limit: int = 50, after: int | None = None
    ) -> list[Message]:
        if thread:
            data = self._get(f"/posts/{thread}/thread")
        else:
            data = self._get(f"/channels/{channel}/posts", per_page=limit)
        posts = data.get("posts", {})
        order = data.get("order", list(posts.keys()))
        # Mattermost returns newest-first order; reverse to oldest-first.
        msgs = [self._build_post(posts[pid]) for pid in reversed(order) if pid in posts]
        if after is not None:
            msgs = [m for m in msgs if m.id > after]
        return msgs[-limit:] if limit else msgs

    def message(self, message_id: int) -> Message | None:
        ref = idmap.resolve(message_id)
        if not ref:
            return None
        _channel, post_id = ref
        try:
            post = self._get(f"/posts/{post_id}")
        except Exception:
            return None
        return self._build_post(post)

    def users(self) -> list[User]:
        out: list[User] = []
        page = 0
        while True:
            members = self._get("/users", page=page, per_page=_PAGE)
            if not members:
                break
            for m in members:
                if m.get("delete_at"):
                    continue
                out.append(
                    User(
                        id=idmap.intern("__user__", m["id"]),
                        name=m.get("username", ""),
                        email=m.get("email", ""),
                    )
                )
            if len(members) < _PAGE:
                break
            page += 1
        return out

    def user(self, user_id: int) -> User | None:
        ref = idmap.resolve(user_id)
        mm_id = ref[1] if ref else None
        if not mm_id:
            return None
        try:
            m = self._get(f"/users/{mm_id}")
        except Exception:
            return None
        return User(id=user_id, name=m.get("username", ""), email=m.get("email", ""))

    def channels(self) -> list[Channel]:
        out: list[Channel] = []
        seen: set[str] = set()
        for team in self._teams():
            page = 0
            while True:
                chans = self._get(
                    f"/users/me/teams/{team}/channels", page=page, per_page=_PAGE
                )
                if not chans:
                    break
                for c in chans:
                    if c["id"] in seen or c.get("type") in ("D", "G"):
                        continue
                    seen.add(c["id"])
                    out.append(
                        Channel(
                            id=idmap.intern("__channel__", c["id"]),
                            name=c.get("name", c["id"]),
                            private=c.get("type") == "P",
                        )
                    )
                if len(chans) < _PAGE:
                    break
                page += 1
        return out

    def channel(self, channel_id: int) -> Channel | None:
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return None
        try:
            c = self._get(f"/channels/{cid}")
        except Exception:
            return None
        return Channel(
            id=channel_id, name=c.get("name", cid), private=c.get("type") == "P"
        )

    def threads(self, channel_id: int, *, limit: int = 20) -> list[str]:
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return []
        try:
            data = self._get(f"/channels/{cid}/posts", per_page=_PAGE)
        except Exception:
            return []
        posts = data.get("posts", {})
        order = data.get("order", list(posts.keys()))
        roots: list[str] = []
        seen: set[str] = set()
        for pid in order:  # newest-first
            post = posts.get(pid, {})
            root = post.get("root_id") or pid
            if root not in seen:
                seen.add(root)
                roots.append(root)
            if len(roots) >= limit:
                break
        return roots

    def channel_members(self, channel_id: int) -> list[int]:
        ref = idmap.resolve(channel_id)
        cid = ref[1] if ref else None
        if not cid:
            return []
        out: list[int] = []
        page = 0
        while True:
            try:
                members = self._get(f"/channels/{cid}/members", page=page, per_page=_PAGE)
            except Exception:
                break
            if not members:
                break
            out.extend(idmap.intern("__user__", m["user_id"]) for m in members)
            if len(members) < _PAGE:
                break
            page += 1
        return out

    def _teams(self) -> list[str]:
        """Return the ids of teams the bot belongs to."""
        try:
            teams = self._get("/users/me/teams")
        except Exception:
            return []
        return [t["id"] for t in teams]
