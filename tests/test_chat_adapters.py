"""Fast, offline unit tests for the platform chat adapters.

Every adapter in ``lib/chat/`` subclasses :class:`lib.chat.adapter.ChatAdapter`
and translates a platform's native objects into the platform-neutral types in
:mod:`lib.chat.types`. These tests exercise that translation against the
contract — construction, ``identity()``, ``post()``, ``react()``,
``history()``/``message()`` — with **every transport mocked** so they run with
no network and without the optional SDKs installed.

How each transport is faked:

* Slack (``slack_sdk``), Discord (``discord.py``), Teams (``msal``),
  Mattermost (``websocket-client``): lightweight fakes are installed into
  ``sys.modules`` *before* the adapter constructs, because those packages are
  optional extras and are NOT installed in this environment. The adapters import
  them lazily, so the fake is what they get.
* requests-based adapters (Telegram, Mattermost REST, Teams Connector/Graph):
  the module's ``requests`` symbol or the instance ``Session`` is monkeypatched
  to return canned JSON.
* WebhookAdapter: a real local test — the inbound ``http.server`` is started on
  an ephemeral port in a thread, a message is POSTed, and the outbound side
  (``requests.post``) is mocked.

Each test uses ``CHAT_STORE_PATH`` pointed at a per-test tmp db so the shared
idmap/msgcache stores never leak between tests or touch ``./data``.
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from types import SimpleNamespace
from typing import Any

import pytest

from lib.chat.adapter import ChatAdapter
from lib.chat.types import Channel, Identity, Message, User

# ── Shared fixtures ────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _chat_store(tmp_path, monkeypatch):
    """Point the shared chat store (idmap + msgcache) at a fresh tmp db."""
    monkeypatch.setenv("CHAT_STORE_PATH", str(tmp_path / "chat.db"))
    yield


class _FakeResponse:
    """Minimal stand-in for a ``requests.Response``."""

    def __init__(self, payload: Any, *, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status
        self.content = b"x" if payload is not None else b""

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


# ═══════════════════════════════════════════════════════════════════════
# Slack
# ═══════════════════════════════════════════════════════════════════════


class _FakeSlackWebClient:
    """Records calls and returns canned Web API payloads."""

    def __init__(self, token: str | None = None) -> None:
        self.token = token
        self.calls: list[tuple[str, dict]] = []

    def _rec(self, _method: str, **kwargs: Any) -> None:
        self.calls.append((_method, kwargs))

    def auth_test(self) -> dict:
        return {"user_id": "UBOT", "user": "maestro"}

    def conversations_list(self, **kwargs: Any) -> dict:
        self._rec("conversations_list", **kwargs)
        return {
            "channels": [
                {"id": "C123", "name": "general", "is_private": False},
                {"id": "C999", "name": "secret", "is_private": True},
            ],
            "response_metadata": {"next_cursor": ""},
        }

    def chat_postMessage(self, **kwargs: Any) -> dict:
        self._rec("chat_postMessage", **kwargs)
        return {"ts": "1700000001.000100"}

    def reactions_add(self, **kwargs: Any) -> dict:
        self._rec("reactions_add", **kwargs)
        return {"ok": True}

    def conversations_history(self, **kwargs: Any) -> dict:
        self._rec("conversations_history", **kwargs)
        all_messages = [
            {
                "ts": "1700000002.000200",
                "user": "UALICE",
                "text": "second <@UBOT>",
                "channel": "C123",
            },
            {
                "ts": "1700000001.000100",
                "user": "UALICE",
                "text": "first",
                "channel": "C123",
            },
        ]
        # Honor `latest` (used by message(message_id)) so single-message fetch
        # returns the message at that ts, not the whole channel.
        latest = kwargs.get("latest")
        if latest is not None:
            all_messages = [m for m in all_messages if m["ts"] == latest]
        return {"messages": all_messages}


@pytest.fixture()
def slack_adapter(monkeypatch):
    """Construct a SlackAdapter with slack_sdk faked and tokens set."""
    fake_client_holder: dict[str, _FakeSlackWebClient] = {}

    def _make_client(token: str | None = None, **_: Any) -> _FakeSlackWebClient:
        client = _FakeSlackWebClient(token)
        fake_client_holder["client"] = client
        return client

    fake_sdk = SimpleNamespace(WebClient=_make_client)
    monkeypatch.setitem(sys.modules, "slack_sdk", fake_sdk)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")

    from lib.chat.slack import SlackAdapter

    adapter = SlackAdapter()
    return adapter, fake_client_holder["client"]


def test_slack_is_chat_adapter(slack_adapter):
    adapter, _ = slack_adapter
    assert isinstance(adapter, ChatAdapter)


def test_slack_identity(slack_adapter):
    adapter, _ = slack_adapter
    ident = adapter.identity()
    assert isinstance(ident, Identity)
    assert ident.name == "maestro"
    assert ident.email == "maestro@slack"
    assert isinstance(ident.user_id, int)


def test_slack_missing_token_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "slack_sdk", SimpleNamespace(WebClient=_FakeSlackWebClient))
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    from lib.chat.slack import SlackAdapter

    with pytest.raises(RuntimeError, match="SLACK_BOT_TOKEN"):
        SlackAdapter()


def test_slack_post_returns_int_and_calls_web(slack_adapter):
    adapter, web = slack_adapter
    mid = adapter.post("general", "", "hello world")
    assert isinstance(mid, int)
    posts = [c for c in web.calls if c[0] == "chat_postMessage"]
    assert len(posts) == 1
    # Channel name resolved to the Slack conversation id, thread normalized.
    assert posts[0][1]["channel"] == "C123"
    assert posts[0][1]["text"] == "hello world"
    assert posts[0][1]["thread_ts"] is None


def test_slack_post_threaded(slack_adapter):
    adapter, web = slack_adapter
    adapter.post("general", "1700000001.000100", "reply")
    posts = [c for c in web.calls if c[0] == "chat_postMessage"]
    assert posts[0][1]["thread_ts"] == "1700000001.000100"


def test_slack_react_resolves_id(slack_adapter):
    adapter, web = slack_adapter
    mid = adapter.post("general", "", "react to me")
    adapter.react(mid, "thumbsup")
    reacts = [c for c in web.calls if c[0] == "reactions_add"]
    assert len(reacts) == 1
    # The int id must resolve back to (channel id, ts).
    assert reacts[0][1]["channel"] == "C123"
    assert reacts[0][1]["timestamp"] == "1700000001.000100"
    assert reacts[0][1]["name"] == "thumbsup"


def test_slack_history_returns_messages_oldest_first(slack_adapter):
    adapter, _ = slack_adapter
    msgs = adapter.history("general")
    assert all(isinstance(m, Message) for m in msgs)
    assert [m.text for m in msgs] == ["first", "second"]  # reversed to oldest-first
    # The @mention markup is stripped from the rendered text.
    assert "<@UBOT>" not in msgs[1].text
    # The mention is still surfaced as a resolved id.
    assert adapter.bot_user_id in msgs[1].mentions


def test_slack_message_by_id(slack_adapter):
    adapter, _ = slack_adapter
    msgs = adapter.history("general")
    fetched = adapter.message(msgs[0].id)
    assert isinstance(fetched, Message)
    assert fetched.id == msgs[0].id


# ═══════════════════════════════════════════════════════════════════════
# Discord
# ═══════════════════════════════════════════════════════════════════════


class _FakeDiscordThread:
    """Marker base used for isinstance(channel, discord.Thread) checks."""


class _FakeSentMessage:
    def __init__(self, channel_id: int, message_id: int) -> None:
        self.channel = SimpleNamespace(id=channel_id)
        self.id = message_id


class _FakeTextChannel:
    def __init__(self, cid: int, name: str) -> None:
        self.id = cid
        self.name = name
        self.sent: list[str] = []
        self.threads: list[Any] = []
        self.members: list[Any] = []

    async def send(self, text: str) -> _FakeSentMessage:
        self.sent.append(text)
        return _FakeSentMessage(self.id, 5001)


class _FakeDiscordClient:
    """Stand-in for ``discord.Client`` — synchronous gateway is never started."""

    def __init__(self, *, intents=None) -> None:
        self.intents = intents
        self.user = SimpleNamespace(id=42, name="maestro")
        self._channels = {100: _FakeTextChannel(100, "general")}
        self.guilds = [
            SimpleNamespace(
                text_channels=list(self._channels.values()),
                members=[SimpleNamespace(id=7, display_name="Ada", bot=False)],
            )
        ]
        self._on_ready = None

    def event(self, fn):
        # The adapter registers on_ready / on_message via @client.event.
        if fn.__name__ == "on_ready":
            self._on_ready = fn
        return fn

    def get_channel(self, cid: int):
        return self._channels.get(cid)

    async def start(self, token: str) -> None:  # pragma: no cover - never run
        pass


@pytest.fixture()
def discord_adapter(monkeypatch):
    """Construct a DiscordAdapter with a fully faked discord.py.

    The real adapter spins a gateway thread and waits on a ready Event; here we
    patch the thread starter to fire ready synchronously so construction does
    not block or touch the network.
    """
    captured: dict[str, _FakeDiscordClient] = {}

    def _client_factory(*, intents=None):
        client = _FakeDiscordClient(intents=intents)
        captured["client"] = client
        return client

    fake_discord = SimpleNamespace(
        Client=_client_factory,
        Thread=_FakeDiscordThread,
        Intents=SimpleNamespace(default=lambda: SimpleNamespace(message_content=False, members=False)),
    )
    monkeypatch.setitem(sys.modules, "discord", fake_discord)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "tok")

    # Don't actually launch the gateway thread: just mark ready.
    real_thread = threading.Thread

    def _fake_thread(*args, **kwargs):
        adapter_self = captured.get("adapter_self")
        if adapter_self is not None:
            adapter_self._ready.set()
        return real_thread(target=lambda: None)

    from lib.chat import discord as discord_mod

    orig_init = discord_mod.DiscordAdapter.__init__

    def _patched_init(self, config=None):
        captured["adapter_self"] = self
        orig_init(self, config)

    monkeypatch.setattr(discord_mod.DiscordAdapter, "__init__", _patched_init)
    monkeypatch.setattr(discord_mod.threading, "Thread", _fake_thread)

    adapter = discord_mod.DiscordAdapter()
    # Drive _call synchronously on the constructed loop so post()/etc. work
    # without a running gateway thread.
    monkeypatch.setattr(
        adapter, "_call", lambda coro: adapter._loop.run_until_complete(coro)
    )
    return adapter, captured["client"]


def test_discord_is_chat_adapter(discord_adapter):
    adapter, _ = discord_adapter
    assert isinstance(adapter, ChatAdapter)


def test_discord_identity(discord_adapter):
    adapter, _ = discord_adapter
    ident = adapter.identity()
    assert ident.name == "maestro"
    assert ident.email == "maestro@discord"
    assert isinstance(ident.user_id, int)


def test_discord_post_returns_int_and_sends(discord_adapter):
    adapter, client = discord_adapter
    mid = adapter.post("general", "", "hi there")
    assert isinstance(mid, int)
    assert client.get_channel(100).sent == ["hi there"]


def test_discord_post_to_thread_id(discord_adapter):
    adapter, client = discord_adapter
    # When the thread is a numeric channel id, post addresses it directly.
    mid = adapter.post("ignored", "100", "threaded")
    assert isinstance(mid, int)
    assert "threaded" in client.get_channel(100).sent


def test_discord_users(discord_adapter):
    adapter, _ = discord_adapter
    users = adapter.users()
    assert all(isinstance(u, User) for u in users)
    assert any(u.name == "Ada" for u in users)


def test_discord_channels(discord_adapter):
    adapter, _ = discord_adapter
    chans = adapter.channels()
    assert all(isinstance(c, Channel) for c in chans)
    assert any(c.name == "general" for c in chans)


# ═══════════════════════════════════════════════════════════════════════
# Telegram (requests session monkeypatched)
# ═══════════════════════════════════════════════════════════════════════


class _FakeTelegramSession:
    """Routes Bot API POSTs to canned ``{"ok": True, "result": ...}`` bodies."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def post(self, url: str, *, json=None, timeout=None) -> _FakeResponse:
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, json or {}))
        result = self._result_for(method, json or {})
        return _FakeResponse({"ok": True, "result": result})

    def _result_for(self, method: str, params: dict) -> Any:
        if method == "getMe":
            return {"id": 9001, "username": "maestro_bot", "first_name": "Maestro"}
        if method == "sendMessage":
            return {
                "message_id": 555,
                "date": 1700000000,
                "text": params.get("text", ""),
                "chat": {"id": params.get("chat_id")},
            }
        if method == "setMessageReaction":
            return True
        if method == "getChat":
            return {"id": params.get("chat_id"), "title": "Group Chat", "type": "supergroup"}
        return {}


@pytest.fixture()
def telegram_adapter(monkeypatch):
    fake_session = _FakeTelegramSession()
    fake_requests = SimpleNamespace(Session=lambda: fake_session)
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")

    from lib.chat.telegram import TelegramAdapter

    adapter = TelegramAdapter()
    return adapter, fake_session


def test_telegram_is_chat_adapter(telegram_adapter):
    adapter, _ = telegram_adapter
    assert isinstance(adapter, ChatAdapter)


def test_telegram_identity(telegram_adapter):
    adapter, _ = telegram_adapter
    ident = adapter.identity()
    assert ident.name == "maestro_bot"
    assert ident.email == "maestro_bot@telegram"


def test_telegram_missing_token_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=lambda: None))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    from lib.chat.telegram import TelegramAdapter

    with pytest.raises(RuntimeError, match="TELEGRAM_BOT_TOKEN"):
        TelegramAdapter()


def test_telegram_post_returns_int_and_calls_sendmessage(telegram_adapter):
    adapter, session = telegram_adapter
    mid = adapter.post("-100123", "", "hello tg")
    assert isinstance(mid, int)
    sends = [c for c in session.calls if c[0] == "sendMessage"]
    assert len(sends) == 1
    assert sends[0][1]["chat_id"] == "-100123"
    assert sends[0][1]["text"] == "hello tg"


def test_telegram_post_then_history_message(telegram_adapter):
    adapter, _ = telegram_adapter
    mid = adapter.post("-100123", "", "cached body")
    # Push-only platform: the message it just sent is in the mirror cache.
    fetched = adapter.message(mid)
    assert isinstance(fetched, Message)
    assert fetched.text == "cached body"
    hist = adapter.history("-100123")
    assert [m.id for m in hist] == [mid]


def test_telegram_react_resolves_via_cache(telegram_adapter):
    adapter, session = telegram_adapter
    mid = adapter.post("-100123", "", "react here")
    adapter.react(mid, "👍")
    reactions = [c for c in session.calls if c[0] == "setMessageReaction"]
    assert len(reactions) == 1
    assert reactions[0][1]["chat_id"] == "-100123"
    assert reactions[0][1]["message_id"] == 555
    assert reactions[0][1]["reaction"] == [{"type": "emoji", "emoji": "👍"}]


def test_telegram_directory_methods_empty(telegram_adapter):
    adapter, _ = telegram_adapter
    # The Bot API cannot enumerate directories — these report "unknown" as [].
    assert adapter.users() == []
    assert adapter.channels() == []
    assert adapter.threads(1) == []
    assert adapter.channel_members(1) == []


# ═══════════════════════════════════════════════════════════════════════
# Mattermost (requests session monkeypatched)
# ═══════════════════════════════════════════════════════════════════════


class _FakeMattermostSession:
    """Routes REST v4 calls to canned JSON keyed by method + path."""

    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.get_calls: list[str] = []
        self.post_calls: list[tuple[str, Any]] = []
        self.delete_calls: list[str] = []

    @staticmethod
    def _path(url: str) -> str:
        return url.split("/api/v4", 1)[-1]

    def get(self, url: str, params=None, timeout=None) -> _FakeResponse:
        path = self._path(url)
        self.get_calls.append(path)
        if path == "/users/me":
            return _FakeResponse(
                {"id": "uBOT", "username": "maestro", "email": "maestro@mm.example"}
            )
        if path.startswith("/channels/") and path.endswith("/posts"):
            return _FakeResponse(
                {
                    "order": ["p2", "p1"],
                    "posts": {
                        "p1": {
                            "id": "p1",
                            "channel_id": "chan1",
                            "user_id": "uALICE",
                            "message": "first post",
                            "create_at": 1700000001000,
                            "root_id": "",
                        },
                        "p2": {
                            "id": "p2",
                            "channel_id": "chan1",
                            "user_id": "uALICE",
                            "message": "second post",
                            "create_at": 1700000002000,
                            "root_id": "",
                        },
                    },
                }
            )
        if path.startswith("/posts/"):  # single post fetch
            pid = path.split("/")[-1]
            return _FakeResponse(
                {
                    "id": pid,
                    "channel_id": "chan1",
                    "user_id": "uALICE",
                    "message": "single post",
                    "create_at": 1700000003000,
                    "root_id": "",
                }
            )
        if path.startswith("/users/"):  # username lookup for _build_post
            return _FakeResponse({"id": "uALICE", "username": "alice"})
        return _FakeResponse({})

    def post(self, url: str, json=None, timeout=None) -> _FakeResponse:
        path = self._path(url)
        self.post_calls.append((path, json))
        if path == "/posts":
            return _FakeResponse({"id": "newpost1"})
        if path == "/reactions":
            return _FakeResponse({"ok": True})
        return _FakeResponse({})

    def delete(self, url: str, timeout=None) -> _FakeResponse:
        self.delete_calls.append(self._path(url))
        return _FakeResponse(None)


@pytest.fixture()
def mattermost_adapter(monkeypatch):
    fake_session = _FakeMattermostSession()
    fake_requests = SimpleNamespace(Session=lambda: fake_session)
    monkeypatch.setitem(sys.modules, "requests", fake_requests)
    monkeypatch.setenv("MATTERMOST_URL", "https://mm.example.com")
    monkeypatch.setenv("MATTERMOST_TOKEN", "bot-token")

    from lib.chat.mattermost import MattermostAdapter

    adapter = MattermostAdapter()
    return adapter, fake_session


def test_mattermost_is_chat_adapter(mattermost_adapter):
    adapter, _ = mattermost_adapter
    assert isinstance(adapter, ChatAdapter)


def test_mattermost_identity_and_auth_header(mattermost_adapter):
    adapter, session = mattermost_adapter
    ident = adapter.identity()
    assert ident.name == "maestro"
    assert ident.email == "maestro@mm.example"
    assert session.headers["Authorization"] == "Bearer bot-token"


def test_mattermost_missing_url_raises(monkeypatch):
    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=lambda: None))
    monkeypatch.delenv("MATTERMOST_URL", raising=False)
    from lib.chat.mattermost import MattermostAdapter

    with pytest.raises(RuntimeError, match="MATTERMOST_URL"):
        MattermostAdapter()


def test_mattermost_post_returns_int_and_calls_rest(mattermost_adapter):
    adapter, session = mattermost_adapter
    mid = adapter.post("chan1", "", "hello mm")
    assert isinstance(mid, int)
    creates = [c for c in session.post_calls if c[0] == "/posts"]
    assert len(creates) == 1
    assert creates[0][1] == {"channel_id": "chan1", "message": "hello mm"}


def test_mattermost_post_threaded_sets_root(mattermost_adapter):
    adapter, session = mattermost_adapter
    adapter.post("chan1", "rootpost", "reply")
    create = next(c for c in session.post_calls if c[0] == "/posts")
    assert create[1]["root_id"] == "rootpost"


def test_mattermost_react_resolves_id(mattermost_adapter):
    adapter, session = mattermost_adapter
    mid = adapter.post("chan1", "", "react to me")
    adapter.react(mid, "tada")
    reactions = [c for c in session.post_calls if c[0] == "/reactions"]
    assert len(reactions) == 1
    assert reactions[0][1] == {
        "user_id": "uBOT",
        "post_id": "newpost1",
        "emoji_name": "tada",
    }


def test_mattermost_history_oldest_first(mattermost_adapter):
    adapter, _ = mattermost_adapter
    msgs = adapter.history("chan1")
    assert all(isinstance(m, Message) for m in msgs)
    # Mattermost returns newest-first; adapter reverses to oldest-first.
    assert [m.text for m in msgs] == ["first post", "second post"]


def test_mattermost_message_by_id(mattermost_adapter):
    adapter, _ = mattermost_adapter
    mid = adapter.post("chan1", "", "find me")
    fetched = adapter.message(mid)
    assert isinstance(fetched, Message)
    assert fetched.text == "single post"


# ═══════════════════════════════════════════════════════════════════════
# Teams (msal faked + requests monkeypatched on the module)
# ═══════════════════════════════════════════════════════════════════════


class _FakeMsalApp:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    def acquire_token_for_client(self, scopes=None) -> dict:
        return {"access_token": "fake-token-for-" + (scopes[0] if scopes else "")}


@pytest.fixture()
def teams_adapter(monkeypatch):
    fake_msal = SimpleNamespace(ConfidentialClientApplication=_FakeMsalApp)
    monkeypatch.setitem(sys.modules, "msal", fake_msal)
    monkeypatch.setenv("TEAMS_APP_ID", "app-123")
    monkeypatch.setenv("TEAMS_APP_PASSWORD", "secret")
    monkeypatch.setenv("TEAMS_TENANT_ID", "tenant-1")

    from lib.chat import teams as teams_mod

    posts: list[tuple[str, dict]] = []

    def _fake_post(url, headers=None, data=None, timeout=None) -> _FakeResponse:
        posts.append((url, json.loads(data) if data else {}))
        return _FakeResponse({"id": "connector-msg-1"})

    monkeypatch.setattr(teams_mod.requests, "post", _fake_post)

    adapter = teams_mod.TeamsAdapter()
    adapter._sent_posts = posts  # type: ignore[attr-defined]
    return adapter, posts


def test_teams_is_chat_adapter(teams_adapter):
    adapter, _ = teams_adapter
    assert isinstance(adapter, ChatAdapter)


def test_teams_identity(teams_adapter):
    adapter, _ = teams_adapter
    ident = adapter.identity()
    assert ident.name == "maestro"
    assert ident.email == "maestro@teams"
    assert isinstance(ident.user_id, int)


def test_teams_missing_creds_raises(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "msal", SimpleNamespace(ConfidentialClientApplication=_FakeMsalApp)
    )
    monkeypatch.delenv("TEAMS_APP_ID", raising=False)
    monkeypatch.delenv("TEAMS_APP_PASSWORD", raising=False)
    from lib.chat.teams import TeamsAdapter

    with pytest.raises(RuntimeError, match="TEAMS_APP_ID"):
        TeamsAdapter()


def test_teams_inbound_then_post_history(teams_adapter):
    adapter, posts = teams_adapter
    # Feed an inbound activity (as the listener would) to register the
    # conversation reference and cache the message.
    events = []
    activity = {
        "type": "message",
        "id": "in-1",
        "text": "@maestro hello",
        "serviceUrl": "https://smba.example/teams",
        "conversation": {"id": "conv-1"},
        "from": {"id": "29:alice", "aadObjectId": "aad-alice", "name": "Alice"},
        "entities": [
            {"type": "mention", "mentioned": {"id": "28:app-123"}},
        ],
    }
    adapter._handle_activity(activity, events.append)

    assert len(events) == 1
    inbound = events[0]
    assert isinstance(inbound.message, Message)
    assert inbound.is_mention is True  # bot id matched the mention entity

    # Now a reply can be posted because the conversation reference is known.
    mid = adapter.post("conv-1", "", "a reply")
    assert isinstance(mid, int)
    assert len(posts) == 1
    url, body = posts[0]
    assert url.endswith("/v3/conversations/conv-1/activities")
    assert body["text"] == "a reply"

    # The outbound message is mirrored into history.
    fetched = adapter.message(mid)
    assert fetched is not None
    assert fetched.text == "a reply"
    hist = adapter.history("conv-1")
    assert {m.text for m in hist} == {"@maestro hello", "a reply"}


def test_teams_post_without_reference_raises(teams_adapter):
    adapter, _ = teams_adapter
    with pytest.raises(RuntimeError, match="conversation reference"):
        adapter.post("unknown-conv", "", "nope")


def test_teams_react_is_noop(teams_adapter):
    adapter, posts = teams_adapter
    # Bot Framework exposes no reaction API; react/unreact are best-effort no-ops.
    assert adapter.react(1, "thumbsup") is None
    assert adapter.unreact(1, "thumbsup") is None
    assert posts == []


# ═══════════════════════════════════════════════════════════════════════
# Webhook (real local inbound server + mocked outbound)
# ═══════════════════════════════════════════════════════════════════════


@pytest.fixture()
def webhook_adapter(monkeypatch):
    monkeypatch.setenv("WEBHOOK_LISTEN_HOST", "127.0.0.1")
    monkeypatch.setenv("WEBHOOK_LISTEN_PORT", "0")  # ephemeral
    monkeypatch.setenv("WEBHOOK_OUTBOUND_URL", "https://example.test/hook")
    monkeypatch.setenv("WEBHOOK_BOT_NAME", "maestro")

    from lib.chat.webhook import WebhookAdapter

    return WebhookAdapter()


def test_webhook_is_chat_adapter(webhook_adapter):
    assert isinstance(webhook_adapter, ChatAdapter)


def test_webhook_identity(webhook_adapter):
    ident = webhook_adapter.identity()
    assert ident.name == "maestro"
    assert ident.email == "maestro@webhook"


def test_webhook_ingest_produces_message(webhook_adapter):
    """The inbound translation path (_ingest) builds a cached Message."""
    msg, is_mention = webhook_adapter._ingest(
        {
            "channel": "general",
            "thread": "",
            "message_id": "abc123",
            "user_id": "u-42",
            "user_name": "Ada",
            "user_email": "ada@example.com",
            "text": "@maestro ping",
            "mention": True,
        }
    )
    assert isinstance(msg, Message)
    assert msg.text == "@maestro ping"
    assert msg.channel == "general"
    assert msg.sender_name == "Ada"
    assert is_mention is True
    # It is addressable as history.
    assert webhook_adapter.message(msg.id) is not None


def test_webhook_post_issues_outbound_and_returns_int(webhook_adapter, monkeypatch):
    import requests

    sent: list[dict] = []

    def _fake_post(url, json=None, headers=None, timeout=None):
        sent.append({"url": url, "json": json, "headers": headers})
        return _FakeResponse({"ok": True})

    monkeypatch.setattr(requests, "post", _fake_post)

    mid = webhook_adapter.post("general", "", "outbound hello")
    assert isinstance(mid, int)
    assert len(sent) == 1
    assert sent[0]["url"] == "https://example.test/hook"
    assert sent[0]["json"] == {
        "type": "message",
        "channel": "general",
        "thread": "",
        "text": "outbound hello",
    }
    # The outbound message is mirrored into the cache and is fetchable.
    assert webhook_adapter.message(mid).text == "outbound hello"


def test_webhook_react_posts_outbound(webhook_adapter, monkeypatch):
    import requests

    sent: list[dict] = []
    monkeypatch.setattr(
        requests, "post", lambda url, json=None, headers=None, timeout=None: (
            sent.append(json) or _FakeResponse({"ok": True})
        )
    )
    msg, _ = webhook_adapter._ingest({"channel": "general", "text": "react target"})
    webhook_adapter.react(msg.id, "thumbsup")
    assert sent[-1]["type"] == "react"
    assert sent[-1]["emoji"] == "thumbsup"


@pytest.mark.slow
def test_webhook_live_inbound_server(monkeypatch, tmp_path):
    """Start the real inbound HTTP server and POST a message to /inbound.

    Asserts the request handler produces a ChatEvent with a Message and ACKs
    with the assigned message id.
    """
    monkeypatch.setenv("CHAT_STORE_PATH", str(tmp_path / "live.db"))
    monkeypatch.setenv("WEBHOOK_LISTEN_HOST", "127.0.0.1")
    monkeypatch.setenv("WEBHOOK_LISTEN_PORT", "0")
    monkeypatch.setenv("WEBHOOK_BOT_NAME", "maestro")

    from lib.chat.webhook import WebhookAdapter

    adapter = WebhookAdapter()

    received: list[Any] = []
    ready = threading.Event()
    server_box: dict[str, Any] = {}

    # Build the handler/server exactly as listen() does, but capture the bound
    # port (port 0 -> ephemeral) instead of blocking forever in this thread.
    from http.server import HTTPServer

    # listen() constructs the server internally; re-create the same handler by
    # invoking listen on a thread and reaching the bound socket once it serves.
    def _serve() -> None:
        # Monkeypatch HTTPServer so we can grab the instance the adapter builds.
        orig_init = HTTPServer.__init__

        def _capture_init(self, addr, handler):
            orig_init(self, addr, handler)
            server_box["server"] = self
            ready.set()

        HTTPServer.__init__ = _capture_init  # type: ignore[method-assign]
        try:
            adapter.listen(received.append)
        finally:
            HTTPServer.__init__ = orig_init  # type: ignore[method-assign]

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    assert ready.wait(timeout=5.0), "inbound server never started"
    server = server_box["server"]
    port = server.server_address[1]

    try:
        payload = json.dumps(
            {"channel": "ops", "text": "@maestro deploy", "user_name": "Ada", "mention": True}
        ).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/inbound",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            body = json.loads(resp.read().decode())
        assert body["ok"] is True
        assert isinstance(body["message_id"], int)

        # Wait for the dispatched event (fired after the ACK).
        deadline = threading.Event()
        for _ in range(50):
            if received:
                break
            deadline.wait(0.05)
        assert received, "no ChatEvent was dispatched"
        event = received[0]
        assert isinstance(event.message, Message)
        assert event.message.text == "@maestro deploy"
        assert event.message.channel == "ops"
        assert event.is_mention is True
    finally:
        server.shutdown()
        server.server_close()
