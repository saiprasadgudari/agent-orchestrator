# Maestro

**A chat-native AI agent orchestrator: mention it in a thread, and it spawns a sandboxed coding-agent session that replies in-line, then cleans up after itself.**

## What it is

Maestro is a long-running Python daemon (`lib/listener.py`, class `ChatListener`) that watches a chat backend for `@mentions`. On each mention it spawns a sandboxed, headless [Claude Code](https://claude.com/claude-code) subprocess scoped to the originating *(channel, thread)*, streams the agent's reply back into that thread, and tears down an ephemeral per-session workspace when the session ends.

The orchestrator enforces a concurrency cap with a FIFO overflow queue, monitors each session for staleness or crashes, and gives every session a curated set of tools over [MCP](https://modelcontextprotocol.io): persistent memory with semantic search, task scheduling, and chat. A pluggable chat layer means the whole system runs end-to-end on a zero-dependency local backend — **no external chat SaaS, message bus, or web framework is required**.

It is built as a portfolio-quality reference for orchestrating autonomous agents safely: ephemeral sandboxing, layered security guardrails, an LLM-as-judge audit pass, and a live monitoring dashboard are all first-class.

## Architecture

The maestro control loop is **mention → spawn → reply → cleanup**:

```
                    ┌──────────────────────────────────────────────┐
   @mention   ───▶  │  ChatListener  (lib/listener.py — daemon)      │
   in a thread      │                                                │
                    │   long-poll chat events ──▶ spawn decision     │
                    │        │                         │             │
                    │        │              at capacity ▼            │
                    │        │                  ┌──────────────┐     │
                    │        │                  │  FIFO queue   │ ◀── overflow
                    │        ▼                  └──────┬───────┘     │
                    │   create ephemeral workspace     │ drain       │
                    │   write per-session mcp.json     ◀─────────────┘
                    └────────────┬─────────────────────────────────┘
                                 │  systemd-run sandbox (Linux)
                                 ▼
                    ┌──────────────────────────────────────────────┐
                    │  Headless Claude Code session (subprocess)     │
                    │                                                │
                    │   MCP servers (stdio):                         │
                    │     • maestro  — memory + scheduling            │
                    │     • chat     — set_context / reply / listen   │
                    │     • project tools (github, vision, ...)       │
                    │                                                │
                    │   PreToolUse guards screen every tool call ──▶ block
                    │   reply() / listen() stream into the thread    │
                    │   end_session() writes .clean_exit marker      │
                    └────────────┬─────────────────────────────────┘
                                 │  session monitor detects exit
                                 ▼
                    ┌──────────────────────────────────────────────┐
                    │  Cleanup: post summary (duration + tokens),    │
                    │  remove workspace, DM admin on crash/timeout,  │
                    │  drain queue → spawn next request,             │
                    │  LLM-as-judge audits the session transcript    │
                    └──────────────────────────────────────────────┘
```

A single-process daemon owns the event loop, the session table, the queue, and the scheduler. Heavy logic is factored into focused `lib/` modules (`session_spawn`, `session_monitor`, `chat_helpers`, `workspace`, `prompt_builder`) so the listener stays a thin orchestrator.

## Features

- **Pluggable, multi-platform chat layer.** A chat platform is integrated by implementing one interface — `ChatAdapter` (`lib/chat/adapter.py`) — in terms of platform-neutral types (channels, threads, `Message`, `User`). The orchestrator depends only on that interface, so the backends are interchangeable and selected with one config line (`chat.backend`):

  | Backend | Module | Transport | Notes |
  |---|---|---|---|
  | **local** | `lib/chat/local.py` | SQLite | Zero-dependency reference — runs the whole system with no SaaS |
  | **slack** | `lib/chat/slack.py` | Web API + Socket Mode | No public webhook needed |
  | **discord** | `lib/chat/discord.py` | gateway + REST | asyncio client bridged to the threaded daemon |
  | **telegram** | `lib/chat/telegram.py` | Bot API (long-poll) | No SDK — just a bot token |
  | **mattermost** | `lib/chat/mattermost.py` | REST v4 + WebSocket | Self-hosted Slack alternative |
  | **teams** | `lib/chat/teams.py` | Bot Framework + Graph | Enterprise; needs an Azure bot registration |
  | **webhook** | `lib/chat/webhook.py` | inbound HTTP + outbound POST | Integrate *any* system with no SDK |

  The agent-side tools (`lib/chat/mcp_server.py`) talk to the same adapter, so a spawned session holds a real conversation on whichever platform is configured. Adding a new platform is one file implementing ~14 methods — see [Write your own adapter](#write-your-own-adapter).
- **Sandboxed sessions.** Each session runs in a fresh, ephemeral workspace (`lib/workspace.py`) under per-session `systemd-run` isolation on Linux, with a read-only merged `.claude/settings.json` so a session cannot disable its own guards.
- **Concurrency + queue.** A configurable concurrency cap (`max_concurrent_sessions`) with a FIFO overflow queue; an init semaphore throttles simultaneous subprocess/MCP startup to avoid contention.
- **Memory with embeddings.** A SQLite-backed memory store (`lib/memory.py`, `lib/embeddings.py`) combining FTS5 full-text search, vector similarity via `sqlite-vec`, and a lightweight knowledge graph — merged with Reciprocal Rank Fusion for hybrid retrieval.
- **Scheduling.** APScheduler-backed recurring (cron) and one-shot tasks (`lib/scheduler.py`, `lib/scheduled_tasks.py`) that spawn sessions on a SQLAlchemy-persisted job store.
- **Security guardrails.** PreToolUse hooks block SSH-private-key exposure (`hooks/guard_ssh.py`), unsafe git / repo operations (`hooks/guard_github.py`), and env-var or credential exfiltration (`hooks/guard_env_dump.py`). Untrusted external content is fenced with consistent markers (`lib/security.py`), sensitive variable names are centralized (`lib/sensitive_env_vars.py`), and an LLM-as-judge (`lib/audit_judge/`) audits each session transcript for policy compliance.
- **Dashboard.** A built-in HTTP server (`lib/http_server.py` + `static/`) exposes live session monitoring and inspection endpoints (`/sessions`, `/chat/channels`, `/chat/users`, `/memory`, `/scheduled`, `/health`).
- **Meeting-transcript routing.** A poller (`lib/transcript_poller.py`) detects new meeting transcripts and uses a context index of channels and subscribers (`lib/channel_index.py`) to route each transcript to the most relevant channel and thread, then spawns a session to summarize it and extract follow-ups.

## Quick start

Maestro uses [uv](https://docs.astral.sh/uv/) for dependency management and runs against a headless [Claude Code](https://claude.com/claude-code) CLI as the agent runtime.

```bash
# 1. Install dependencies into a virtualenv
uv sync

# 2. (Optional) review configuration
$EDITOR config/config.yaml          # concurrency, ports, paths, timezone

# 3. Run the listener daemon (foreground)
uv run python -m lib.listener
```

The default `chat.backend: local` points the daemon at a SQLite chat store (`./data/chat.db`). Because the local backend ships as the reference chat implementation, the listener comes up and serves a complete mention → spawn → reply loop **with no external service to provision** — no chat SaaS, no message broker.

To drive it end-to-end, post a mention into the local store from another shell:

```python
from lib.chat import post_user_message
post_user_message("general", "hello", "you@example.com", "@maestro what can you do?")
```

The listener picks up the mention, spawns a session, and the reply lands back in the `general` channel under the `hello` thread. The dashboard is served at `http://localhost:8150` (`agent.http_port`).

### Run it on a real platform

The same daemon drives a real workspace by switching `chat.backend` and supplying credentials — no code changes:

```bash
# Slack — bot token (chat:write, reactions, history, users) + app token (Socket Mode)
uv sync --extra slack        && export SLACK_BOT_TOKEN=xoxb-… SLACK_APP_TOKEN=xapp-…

# Discord — bot token with the Message Content privileged intent
uv sync --extra discord      && export DISCORD_BOT_TOKEN=…

# Telegram — just a bot token from @BotFather (no extra deps)
export TELEGRAM_BOT_TOKEN=…

# Mattermost — server URL + bot token
uv sync --extra mattermost   && export MATTERMOST_URL=https://mm.example.com MATTERMOST_TOKEN=…

# Generic webhook — integrate any system (no extra deps)
export WEBHOOK_OUTBOUND_URL=https://your-app/inbound

# then set chat.backend in config.yaml and run:
uv run python -m lib.listener
```

Each adapter maps the platform's native objects (Slack `ts`/threads, Discord snowflakes, Telegram chats/forum topics, Mattermost posts/root-ids) onto Maestro's channel/thread/`Message` model, so the listener, session tools, and dashboard are **identical across platforms**. Push-only platforms (Telegram, Teams, webhook) mirror messages into a shared cache so history works without a platform history API.

### Write your own adapter

Subclass `ChatAdapter` (`lib/chat/adapter.py`) and implement its methods in terms of the types in `lib/chat/types.py` (`Message`, `User`, `Channel`, `Identity`, `ChatEvent`):

```python
from lib.chat.adapter import ChatAdapter
from lib.chat.types import ChatEvent, Identity, Message

class MyPlatformAdapter(ChatAdapter):
    def identity(self) -> Identity: ...
    def listen(self, on_event): ...                 # block; call on_event(ChatEvent) per inbound msg
    def post(self, channel, thread, text) -> int: ...
    def history(self, channel, thread=None, *, limit=50, after=None) -> list[Message]: ...
    # …react/unreact, dm, message, users, channels, threads, channel_members
```

Register it in `get_adapter()` (`lib/chat/__init__.py`) under a new `chat.backend` value. String-id platforms use `lib/chat/idmap.py` for stable int ids; push-only platforms use `lib/chat/msgcache.py`. Every adapter is unit-tested with mocked transports in `tests/test_chat_adapters.py` — copy a case for yours.

Optional integrations degrade gracefully: tools whose API keys are unset return error messages instead of crashing. Memory embeddings use `OPENAI_API_KEY` if present and fall back to lexical FTS5 search otherwise.

## How it works

1. **Watch.** The listener long-polls the chat backend's append-only event log. Each event carries a `mentioned` flag; only mentions trigger a spawn. Guests are blocked from spawning unless whitelisted (`access_control`).
2. **Spawn.** On a mention, the daemon creates an ephemeral workspace named after the session id, writes a per-session `mcp.json`, and launches a headless `claude` subprocess. Spawn-time environment variables (`SESSION_CHANNEL`, `SESSION_THREAD`, `TRIGGER_MESSAGE_ID`, `SESSION_USER_EMAIL`, …) seed the session so it auto-joins the right thread.
3. **Tool up.** Each session gets per-session MCP servers over stdio: `maestro` (memory + scheduling, `lib/mcp_server.py`), `chat` (`lib/chat/mcp_server.py` via `lib/start_chat_mcp.py`), plus project tools declared in `.mcp.json` (GitHub search, vision, CircleCI, Notion).
4. **Converse.** The agent calls `set_context()` to load thread history, does its work, and `reply()`s into the thread. `listen()` long-polls for follow-ups and also surfaces scheduled tasks injected by the daemon, so a single session can hold a real back-and-forth.
5. **Guard.** Every tool call passes through PreToolUse hooks that block credential, SSH-key, and unsafe-git operations before they execute. The session cannot edit its own read-only guard settings.
6. **Close.** The agent calls `end_session()`, which optionally posts a final message and writes a `.clean_exit` marker. The session monitor detects the exit, posts a summary with duration and token count, DMs the admin on a crash or timeout, removes the workspace, and drains the queue to spawn the next waiting request.
7. **Audit.** A SessionEnd pass feeds the transcript to an LLM-as-judge that scores it against a policy rubric, providing an after-the-fact compliance signal independent of the inline guards.

Concurrency, queueing, and the scheduler all run inside the one daemon process; sessions are the only subprocesses.

## Project layout

| Path | Responsibility |
|------|----------------|
| `lib/listener.py` | `ChatListener` daemon: event loop, session table, queue, orchestration facade |
| `lib/session_spawn.py` | Workspace setup, subprocess launch, queue drain |
| `lib/session_monitor.py` | Staleness watchdog, exit classification, farewell messages |
| `lib/workspace.py` | Ephemeral per-session workspaces and generated `mcp.json` |
| `lib/chat/` | Pluggable chat layer: `ChatAdapter` interface + Local / Slack / Discord / Telegram / Mattermost / Teams / Webhook adapters, agent-side MCP server, shared id map + message cache |
| `lib/mcp_server.py` | `maestro` MCP server — memory and scheduling tools |
| `lib/memory.py`, `lib/embeddings.py` | SQLite memory store: FTS5 + vector search + knowledge graph |
| `lib/scheduler.py`, `lib/scheduled_tasks.py` | APScheduler-backed recurring and one-shot tasks |
| `lib/security.py`, `lib/sensitive_env_vars.py` | Untrusted-content wrapping and sensitive-variable inventory |
| `lib/audit_judge/` | LLM-as-judge session-transcript auditing |
| `lib/transcript_poller.py`, `lib/channel_index.py` | Meeting-transcript detection and channel/thread routing |
| `lib/http_server.py`, `static/` | Dashboard and inspection HTTP endpoints |
| `hooks/` | PreToolUse security guards (SSH, GitHub, env-dump) and session hooks |
| `tools/` | Standalone project MCP servers (GitHub search, vision) |
| `config/` | `config.yaml` runtime settings and `system_prompt.md` agent prompt |
| `tests/` | 697 pytest tests (incl. mocked adapter tests for all 7 backends) |

## Tech

Python 3.12 · [fastmcp](https://github.com/jlowin/fastmcp) · SQLite (+ [sqlite-vec](https://github.com/asg017/sqlite-vec)) · [APScheduler](https://apscheduler.readthedocs.io/) · [SQLAlchemy](https://www.sqlalchemy.org/) · [rich](https://github.com/Textualize/rich) · [uv](https://docs.astral.sh/uv/) · optional [slack_sdk](https://github.com/slackapi/python-slack-sdk) · [discord.py](https://github.com/Rapptz/discord.py) · [websocket-client](https://github.com/websocket-client/websocket-client) · [msal](https://github.com/AzureAD/microsoft-authentication-library-for-python) · headless Claude Code CLI as the agent runtime · 697 tests via pytest · ruff-clean.
