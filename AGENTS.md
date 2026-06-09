# Maestro — Architecture & Engineering Guide

Maestro is a chat-native AI agent orchestrator. A long-running Python daemon
watches a chat backend for @mentions; on each mention it spawns a sandboxed,
headless Claude Code subprocess scoped to that `(channel, thread)`, streams the
reply back into the thread, enforces a concurrency cap with a FIFO overflow
queue, monitors the session, and tears down an ephemeral per-session workspace
on exit.

This document is the contributor-facing deep-dive into how the running system
fits together and where the sharp edges are. It assumes you have already read
the README for setup. Code references use module paths under `lib/`.

```
Tech:  Python 3.12 · fastmcp · SQLite (+ sqlite-vec, FTS5) · APScheduler ·
       SQLAlchemy · rich · uv. Headless Claude Code CLI as the agent runtime.
Tests: pytest (656 tests). Lint: ruff-clean.
```

---

## 1. The Daemon

`lib/listener.py` defines `ChatListener`, the single long-running process. It is
deliberately a thin orchestrator; the heavy lifting lives in focused modules:

| Module | Responsibility |
| --- | --- |
| `lib/session_spawn.py` | Workspace setup, CLI/sandbox command build, subprocess launch, queue drain |
| `lib/session_monitor.py` | Staleness watchdog, exit classification, farewell + history record |
| `lib/session_resume.py` | Restart recovery and auto-resume of abandoned sessions |
| `lib/chat_helpers.py` | Event handling, reactions, DMs, user resolution, message polling |
| `lib/scheduled_tasks.py` | APScheduler callback, collision handling, deferred injection |
| `lib/prompt_builder.py` | Context-index fetch/inject, memory retrieval/formatting |

### Startup order (`run()`)

Order matters; several steps depend on earlier ones having completed:

1. DB init (`session_history.db`) → `chown` shared DBs to the sandbox user.
2. **HTTP bind early** so the dashboard is live during the (slower) recovery
   steps. A bind failure is *deferred*: cleanup/recovery still run, and the
   error is re-raised after the orphan-cleanup thread starts but before the
   scheduler.
3. Kill orphan systemd units from a previous run (sandbox only) — *before*
   stale-workspace cleanup, so we never delete a workspace whose unit is still
   alive.
4. Restart recovery (`recover_from_restart`) — re-attach sessions snapshotted at
   the last shutdown.
5. Stale-workspace cleanup, excluding orphan + recovered workspaces.
6. npm cache sync for npx-based MCP servers (blocking; see §9).
7. Orphan-log recovery (background thread) — reads each orphan workspace's
   `metadata.json` for channel/thread before that workspace is removed in the
   thread's `finally`.
8. Orphan-reaper thread.
9. Scheduler start + initial rebind + periodic rebind thread.
10. (Optional) transcript poller.

### Concurrency cap & queue

`config.agent.max_concurrent_sessions` bounds live sessions. When at capacity, a
new mention is appended to `self.queue` (a `deque`) as a `QueuedRequest`. The
queue drains **only when a session ends** — idle/listening sessions still hold
their slot. `_active_count_locked()` counts listener-managed sessions only;
sentinels (`process=None`) count because they reserve a slot. External
interactive `claude` terminals are intentionally *not* counted (a `pgrep`-based
count can't see through `systemd-run` wrapper PIDs).

---

## 2. Threading & Process Safety

The daemon is multithreaded (event dispatch, per-session monitors, per-session
chat pollers, scheduler rebind, transcript poller). The invariants below keep it
correct under the CPython GIL.

- **`sessions_lock` guards both `active_sessions` and `queue`.** Never make a
  chat API call or do blocking I/O while holding it.
- **Non-blocking event dispatch.** `handle_event` runs privacy/guest checks,
  then dispatches `spawn_session` onto a daemon thread so the event loop stays
  live. Blocked events (private channel or guest user) reply with a block notice
  before returning. Caches keyed by `sender_id` / `stream_id` (role, privacy,
  name) are plain dicts — safe because single key read/write is GIL-atomic.
- **TOCTOU-safe spawn.** `spawn_session` holds `sessions_lock` across the
  active-check, capacity-check, and *sentinel insertion*
  (`ActiveSession(process=None)`). The sentinel reserves the slot before the fork
  so two concurrent mentions can't both pass the cap.
- **Monitor thread owns all session cleanup.** Terminating a session
  (`DELETE /sessions/{id}`) only signals: `systemctl stop` → `process.terminate()`
  → `process.kill()`. It does **not** touch `stop_event` or `active_sessions` —
  adding cleanup there races the monitor.
- **`stop_event.set()` before `rmtree`.** Both `monitor_session` and
  `_cleanup_all` do this so the per-session chat poller stops writing into a
  workspace that's about to be deleted. New cleanup paths must too.
- **`init_semaphore`** (a `BoundedSemaphore`, size `agent.max_concurrent_inits`)
  gates concurrent `Popen()` + MCP-init to avoid tool-registration failures
  under CPU contention. Acquired in `spawn_session` *after* the sentinel;
  released in `monitor_session` after MCP tool validation (or on any exit path).
  **Release MUST precede `drain_queue()`** — otherwise the monitor self-deadlocks
  (holds permit → drain → spawn → acquire → blocks forever). The
  `init_semaphore_held` flag prevents double-release (`BoundedSemaphore` raises
  `ValueError` on over-release). Never hold `sessions_lock` while waiting on it.
- **SQLite concurrency.** All shared DBs run in WAL mode with `busy_timeout`
  (memory DB and session history set `busy_timeout=5000`; the scheduler engine
  sets both via a SQLAlchemy pool event; the chat store sets `busy_timeout=10000`).
  Any new `sqlite3.connect()` must set WAL + a busy timeout or risk
  `SQLITE_BUSY` under concurrency. There is no file locking on memory writes —
  WAL is the only guard.
- **Killing `claude` doesn't kill its MCP children.** The orphan-reaper thread
  (`lib/orphan_cleanup.py`) handles strays; it filters to `python`/`python3`/`uv`
  processes only. Patterns that match system-prompt content would kill live
  sessions — don't add them.

---

## 3. Session Lifecycle

A session is one Claude Code subprocess in an ephemeral workspace, identified by
a single `uuid4` used everywhere (workspace folder, log file, systemd unit,
dashboard, `--resume`).

### Spawn (`spawn_session`)

1. Acquire `sessions_lock`; dedup on `(channel.lower(), thread.lower())`; on
   capacity, queue; otherwise insert the sentinel and release the lock.
2. React with `eyes` on the trigger message (outside the lock).
3. Load a per-session OAuth token (`load_auth_with_email`); bail early if all
   tokens are rate-limited.
4. Acquire `init_semaphore` (bounded by `session_init_timeout`).
5. Create the workspace (§4), generate `mcp.json` + merged settings (§5), build
   prompts, then `Popen` the agent.
6. Replace the sentinel with the real `ActiveSession`; start the monitor thread
   and (for real channels) the chat-poller thread.

Anything that fails between steps 4–6 releases the semaphore, removes the
sentinel, cleans the workspace, and drains the queue. `ActiveSession.process`
can therefore be `None` — every `.process` access must guard for it.

**Prompt construction** lives in `session_spawn.py`. The system prompt
(`config/system_prompt.md`) is templated with the bot name, optionally has a
context-index block injected, and gets a **Session Identity** block appended
(channel, thread, session ID, type, requester, trigger message ID). The startup
user turn is assembled as: `<agent_memory>` (auto-recalled, §6) → conversation
history → trigger/instruction. Memory sits at the top of the user turn (not the
system prompt) so it doesn't consume the end-of-prompt attention slot and keeps
the system prompt cache-stable.

For mention sessions, `_pre_inject_context()` fetches up to ~20 recent messages
and embeds them directly in the startup prompt (capped at **48 KB UTF-8**; oldest
messages dropped until it fits, then hard-truncated). On success the session
skips `set_context()` entirely, because the chat MCP server auto-initializes from
`SESSION_CHANNEL`/`SESSION_THREAD` (§5). On failure it falls back to a
`set_context()`-based prompt. The agent can always call `get_messages()` for more
history.

### Monitor (`monitor_session`)

1. **MCP init validation.** Poll the init JSONL (~60s) for the tool manifest.
   Claude Code (Node) block-buffers redirected stdout, and a failing MCP server
   can take 10–15s to time out, so the poll is staged. If the chat tools
   (`set_context`/`reply`/`listen`) are missing, terminate and retry up to 3×
   with linear backoff.
2. Release the `init_semaphore` once init succeeds.
3. **Staleness watchdog.** Poll every 60s; if the log file's mtime is older than
   `stale_seconds`, kill the session. On Linux, `systemctl stop` the unit first
   (`process.terminate()` only hits the `systemd-run --pipe` wrapper, not the
   inner `claude`).
4. On exit, classify the reason (§7), record to `session_history.db`, post a
   farewell, clean up the listening reaction, remove the workspace, release the
   semaphore (safety net), and drain the queue.

`stale_seconds = CLAUDE_CODE_STREAM_CLOSE_TIMEOUT/1000 + 600` (floor 600s) and
**must** exceed the stream-close timeout, or the watchdog would kill sessions
Claude still considers alive. A `.clean_exit` marker drops the effective timeout
to a 120s grace period so a zombie wrapper can't hold the thread slot for hours.

### Restart & auto-resume

`_cleanup_all` snapshots active sessions before killing them; `recover_from_restart`
re-attaches them on the next boot. An `ABANDONED` exit (clean code 0 but no
`.clean_exit`) auto-resumes once via `--resume <session_id>`.

---

## 4. Ephemeral Workspaces

`lib/workspace.py` creates one directory per session under
`config.workspaces_path`, named by session ID, removed on exit
(`workspaces.cleanup_on_end`). Stale workspaces from crashes are swept at
startup by age.

Each workspace contains:

- **An empty `.git/` directory.** This makes Claude Code treat the workspace as
  a project root, which is what makes `--setting-sources 'project'` load the
  workspace's `.claude/settings.json`. **Removing it silently disables all
  session settings and hooks.**
- **`.claude/{agents,skills,commands}`** — *copied* from the project, never
  symlinked. A symlink would leak `PROJECT_ROOT` and let the session browse the
  source tree.
- **`.claude/settings.json`** — a merge of project config with session-specific
  hooks, written `0o444` (read-only) so a session can't disable its own guards.
  Claude Code writes permission grants to `settings.local.json`, not here.
- **`.hooks/`** — copies of the guard/poller hook scripts, referenced via
  `$CLAUDE_PROJECT_DIR/.hooks/...` (cwd drifts mid-session, so absolute
  PROJECT_ROOT paths can't be used and are hidden by the sandbox tmpfs anyway).
- **`mcp.json`** + **`metadata.json`** (channel, thread, type, dashboard URL).
- **A writable per-session `.venv`.** A minimal `pyproject.toml` is scaffolded
  and `uv sync` run, then the workspace `.venv/bin` is prepended to `PATH` so the
  agent can `uv add <pkg>` and have `python3` resolve to the workspace
  interpreter. The project `.venv` (read-only bind mount) is the fallback.
- **File-marker contract files** (§5) written at runtime.

---

## 5. The Pluggable Chat Layer

A chat platform is integrated by implementing **one** interface; the
orchestrator never imports a platform SDK directly. No external chat SaaS is
required to run (the local backend is the default).

### The interface — `lib/chat/adapter.py` + `lib/chat/types.py`

`ChatAdapter` (ABC) is the entire contract: `identity()`, `listen(on_event)`
(the blocking @mention event loop), `post`/`dm`/`react`/`unreact`,
`history`/`message`, and `users`/`user`/`channels`/`channel`/`threads`/
`channel_members`, plus overridable `is_channel_private`/`user_role`. Everything
is expressed in the platform-neutral dataclasses in `types.py`: `Message`
(channel, thread, sender, text, ts, mentions, reactions), `User`, `Channel`,
`Identity`, and `ChatEvent` (a `Message` + `is_mention`). Message ids are
integers throughout the orchestrator.

`get_adapter(config)` (in `lib/chat/__init__.py`) selects the implementation
from `config.chat.backend`.

### Adapters

- **`lib/chat/local.py` — `LocalAdapter`** (default). Backed by the SQLite store
  in `backend.py`; runs the whole system end to end with no external service.
  Used by the test suite and demos.
- **`lib/chat/slack.py` — `SlackAdapter`.** `slack_sdk` Web API for reads/writes,
  Socket Mode for the event loop (no public webhook needed). A *thread* is a
  Slack `thread_ts`; the bot replies threaded under the message that mentioned it.
- **`lib/chat/discord.py` — `DiscordAdapter`.** `discord.py` runs in a dedicated
  event-loop thread; the sync adapter methods bridge into it with
  `run_coroutine_threadsafe`. Discord text channels map to channels, Discord
  threads to threads.
- **`lib/chat/telegram.py` — `TelegramAdapter`.** Bot API over plain `requests`
  (no SDK); `getUpdates` long-poll is the event loop. Push-only — see the cache
  note below.
- **`lib/chat/mattermost.py` — `MattermostAdapter`.** REST v4 + the WebSocket
  events API. Full history/user/channel APIs, so it uses `idmap` (no cache).
- **`lib/chat/teams.py` — `TeamsAdapter`.** Bot Framework Connector (send) +
  Microsoft Graph (directory) via `msal`; an HTTP receiver takes inbound
  activities. Needs an Azure bot registration with a public messaging endpoint;
  push-only.
- **`lib/chat/webhook.py` — `WebhookAdapter`.** Platform-agnostic, stdlib-only:
  an inbound HTTP endpoint + outbound POSTs. Integrates any system with no SDK,
  and is fully runnable/testable locally.

**Integer ids.** Platforms with string ids (Slack `ts`, Discord snowflakes,
Mattermost/Teams ids) get a stable `int` via `lib/chat/idmap.py`
(`intern((scope, native)) → int`), backed by the shared store so the listener
and each per-session MCP process agree. **Push-only platforms** (Telegram,
Teams, webhook) can't fetch arbitrary history, so they mirror every message into
`lib/chat/msgcache.py` (also shared-store-backed); `history()`/`message()` read
from it. SDKs (`slack_sdk`, `discord.py`, `websocket-client`, `msal`) are
optional extras, imported lazily so the maestro installs and tests without them.
Every adapter is unit-tested against mocked transports in
`tests/test_chat_adapters.py`.

### Agent-side MCP server — `lib/chat/mcp_server.py`

Launched per session via `lib/start_chat_mcp.py` (a stable entry point kept
separate so the `mcp.json` command doesn't change when the module is
reorganized). It exposes the conversation tools to the agent:

`set_context` · `reply` · `send_message` · `send_direct_message` ·
`add_reaction` / `remove_reaction` · `get_messages` · `get_message_by_id` ·
`listen` · `resolve_name` · `get_user_info` · `list_channels` ·
`get_channel_threads` · `end_session`

Per-session state (active channel/thread, last-seen id) is process-local and
seeded from environment variables the orchestrator sets at spawn:
`SESSION_CHANNEL`/`SESSION_THREAD` (auto-join target — when present the agent can
skip `set_context()`), `TRIGGER_MESSAGE_ID`, `SESSION_USER_EMAIL`,
`SESSION_ID`/`DASHBOARD_BASE_URL` (for the first-message trace-link prefix),
`WORKSPACE_PATH` (where markers are written), and `CHAT_STORE_PATH`.

The **first outgoing message** is prefixed with a clickable dashboard trace link
(`[[trace]](…/?session=<id>)`), with the separator chosen by content shape
(block-markdown → `\n\n`, prose → single space). This is a presentation concern
kept in the server, not the store.

### Local backend — `lib/chat/backend.py`

The store behind `LocalAdapter`: a single WAL-mode SQLite file shared across the
daemon and every per-session MCP server (file-level access is the only IPC
needed). Tables: `users`, `channels`, `channel_members`, `messages`,
`reactions`, and an append-only `events` log used for long-poll delivery
(`events_since(after_id)` is how the event loop sees new mentions). Roles use a
coarse owner→member→guest ladder; only the guest tier is load-bearing (guests
are blocked from spawning sessions unless whitelisted via
`access_control.guest_whitelist`).

### File-marker contract

The agent process and the daemon do not share memory; they coordinate through
marker files in the workspace:

| Marker | Writer | Reader | Meaning |
| --- | --- | --- | --- |
| `.clean_exit` | `end_session("")` (chat MCP) | monitor | Graceful close → 120s cleanup grace; classified `CLEAN` |
| `.last_sent_message_id` | every chat-MCP send | monitor / `_cleanup_all` | Last message the session posted (used to react on the *bot's* message and to remove the stuck listening reaction) |
| `.listen_interrupt` | scheduler injector | chat-MCP `listen()` **or** `chat_poll.sh` | Deferred scheduled task delivered into a live session |
| `.pending_messages_hook` | per-session chat poller | `chat_poll.sh` (PostToolUse) | New chat messages, pre-formatted as hook JSON |

`.listen_interrupt` is shared by two consumers — `listen()` (polls while idle)
and the PostToolUse hook (fires after each tool call). They are effectively
mutually exclusive (idle vs. actively-calling-tools), so first-consumer-wins
gives at-least-once delivery with rare duplicates in the transition window.
Concurrent cron fires serialize via `fcntl.flock` on `.listen_interrupt.lock`
and **append** rather than overwrite (`inject_into_session`).

---

## 6. Per-session MCP Servers

`generate_mcp_json()` loads the project `.mcp.json` first, then injects two
session-specific servers (overwriting any same-named entries), because they need
runtime values (`WORKSPACE_PATH`, `SESSION_ID`, `TRIGGER_MESSAGE_ID`, config
paths) unavailable at static-config time:

- **`maestro`** (`lib/mcp_server.py`) — memory + scheduling tools.
- **`chat`** (`lib/chat/mcp_server.py` via `lib/start_chat_mcp.py`) — the chat
  tools above.

All other servers in `.mcp.json` (project tools — e.g. code/GitHub search,
vision, CI, docs/notes, hosted MCP services) pass through with a `cd`-rewrite so
relative commands resolve from `PROJECT_ROOT`, but get **no** session env vars.
**Don't add `maestro`/`chat` to `.mcp.json`** — they'd be silently overridden.

`memory_search`/`memory_write` and the scheduling tools all read configuration
from `os.environ` set in the `mcp.json` `env` block. The listener and the MCP
servers share **no in-process state** — config flows one-way:
`config.yaml` → listener → per-session `mcp.json` env → `os.environ`. Anything
read in both (e.g. `DISPLAY_TIMEZONE`) must be set in both the subprocess `env`
(for hooks) and the `mcp.json` env (for MCP servers), or timezones diverge.

> **FastMCP footgun:** an `@mcp.tool()` cannot call another `@mcp.tool()` — it
> fails at runtime. Extract shared logic into a plain helper.

---

## 7. Memory

`lib/memory.py` (+ `lib/embeddings.py`) is a SQLite memory store with three
tables in `memory_index.db`: `memory_entries` (canonical), `memory_fts` (FTS5
index, rebuilt from entries and incrementally updated on writes), and
`memory_facts` (normalized subject-predicate-object triples — the **sole** source
of truth for facts, indexed on `(subject, predicate)` and `(object)`).

- **Three search modes** (`memory_search(..., mode=)`): `hybrid` (default —
  FTS5 + vector similarity merged via Reciprocal Rank Fusion), `facts` (SPO
  triple lookup for known relationships), `entity` (everything mentioning a
  named entity). Picking the wrong mode produces noisy results.
- **sqlite-vec is a soft dependency.** When unavailable it degrades to FTS5,
  then to `LIKE`. The fallback chain is guarded by an `ImportError` check.
- **Embeddings** come from OpenAI's API (`text-embedding-3-large`, 3072-dim,
  `lib/embeddings.py`) and degrade gracefully to `None` when `OPENAI_API_KEY`
  is absent or a call fails.
- **Auto-injection** (`retrieve_and_format_memory`, 3s hard timeout) builds the
  `<agent_memory>` block prepended to the startup user turn: Key Facts (SPO
  triples), Recent Context (full entries), and "Deeper Memory Available" counts
  as a cue to call `memory_search()` for more.
- **Entries are never hard-deleted.** Supersession (`mark_memory_superseded`,
  `memory_bulk_supersede`) sets `stale=1` + `valid_until`, removes the entry from
  FTS, and invalidates derived facts. Never `DELETE FROM memory_entries`.
- **`importance` (1–5)** replaced the old `permanent` flag, which is kept in the
  signature only for backward compatibility and is ignored.
- **Taxonomy is centralized.** `CANONICAL_PREDICATES`, `VALID_CATEGORIES`, and
  `PREDICATE_ALIASES` live in `memory.py`; importers must reuse them. Unknown
  predicates fall back to `relates_to` — always go through `normalize_predicate()`.
  `memory_write_topic()` sanitizes names for path-traversal safety; don't bypass
  it with raw DB writes.
- **Consolidation tools** (`memory_stats`, `memory_scan`, `memory_find_duplicates`,
  `memory_find_contradictions`, `memory_bulk_supersede`, `memory_merge`,
  `memory_update_entry`) are designed for maintenance crons. `memory_merge` is
  atomic (supersede + insert in one transaction).
- **`SKIP_MEMORY_WRITE`** disables writes for a session; the flag is plumbed
  scheduler → `scheduled_tasks` → env var → MCP server enforcement.

---

## 8. Scheduling

`lib/scheduler.py` + `lib/scheduled_tasks.py` wrap APScheduler (SQLAlchemy
SQLite jobstore) to run recurring and one-shot tasks that spawn sessions. The
MCP scheduling tools are `schedule_task`, `schedule_oneshot`, `list_scheduled`,
`get_scheduled`, `cancel_scheduled`, `update_scheduled`.

- **Rebind callbacks must be module-level free functions.** APScheduler pickles
  by qualified module path, so bound methods fail to unpickle on restart. Jobs
  store a placeholder callback and are rebound to
  `execute_scheduled_task_dispatch` at startup and every 15s thereafter. The
  15s loop + `scheduler.wakeup()` are required because APScheduler 3.x doesn't
  detect cross-process inserts from the MCP server processes.
- **POSIX vs. ISO day-of-week.** Crons are entered POSIX-style (Sun=0) but
  APScheduler uses ISO (Mon=0). `posix_dow_to_iso()` / `iso_dow_to_posix()`
  convert at the boundaries — change one without the other and crons fire on the
  wrong day.
- **Timezone is required** at creation; `CronTrigger(timezone=tz)` handles DST.
  Don't bake UTC offsets. Stored jobs missing a tz fall back to UTC silently.
- **Sub-hourly crons require `expires_at` (≤ 24h).** `_validate_frequency()`
  rejects any sub-hourly `CronTrigger` without it; `expires_at` becomes the
  trigger's `end_date` so APScheduler auto-removes the job (no custom reaping).
- **Jitter (`jitter=30`)** spreads new cron fires by 0–30s to avoid init
  stampedes; it applies only to newly created jobs and never to one-shots.
  `_min_fire_interval()` measures on a jitter-free trigger copy to avoid false
  rejections.
- **Collision handling.** If a scheduled task targets a channel/thread with a
  live session, it is **not** skipped or rescheduled — it's injected inline via
  `.listen_interrupt` (`build_deferred_context` → `inject_into_session`), and a
  human-visible "already running — queued" notice is posted.
- **`job_id`** (`uuid4().hex`) flows kwargs + `add_job(id=…)` →
  `execute_scheduled_task` → `spawn_session` → `session_history.trigger_ref`.

---

## 9. Security Guardrails

The security model is layered: system-prompt policy reduces the *attempt* rate;
PreToolUse hooks are the *mechanical floor* that blocks at runtime; an
LLM-as-judge audits *retroactively*.

### PreToolUse guards (`hooks/guard_*.py`)

All read JSON from stdin and emit a `permissionDecision: "deny"` JSON on block.
They run under the **project** `.venv` python (read-only bind mount), never bare
`python3`, so the agent can't shadow stdlib by `uv add`-ing a same-named package
into the workspace venv.

- **`guard_ssh.py`** — blocks reading/printing/copying/uploading SSH **private**
  keys (`id_*`, excluding `*.pub`). Safe auth uses (`ssh -i`, `ssh-add`,
  `ssh-keygen`) are allowed.
- **`guard_github.py`** — three rule families behind one cheap-hint pre-filter:
  (a) signing/hook bypass (`--no-gpg-sign`, `-c commit.gpgsign=false`,
  `--no-verify`, `maestro.hooksPath`, env-var routes); (b) public-repo
  creation/exposure (requires explicit approval); (c) ad-hoc per-repo
  collaborator adds (access should go through org membership). Bypass limits are
  documented in the hook header (indirect shell tricks, raw `curl` to the API,
  file-based JSON bodies).
- **`guard_env_dump.py`** — blocks env dumps (`env`, `printenv`, `set | grep`,
  `echo $SENSITIVE_VAR`, `cat /proc/*/environ`) and credential-file reads
  (`/etc/environment`, `.env`, the chat config, `mcp.json`, `oauth.yaml`,
  `credentials.json`). Runs on **both** Bash and Read so the `/proc/environ`
  path can't be reached by routing around Bash. The canonical sensitive-var list
  lives in `lib/sensitive_env_vars.py`; the hook keeps an inline copy that
  `tests/test_sensitive_env_vars_sync.py` enforces equality on.
- **`end_session_guard.py`** — forces `end_session("")` to be called with an
  explicit empty string (so the server can't apply a canned farewell) and blocks
  the disabled `sign_off()`. Farewell text goes through `reply()`; the listener
  adds emoji reactions automatically.

### Untrusted-content wrapping

`lib/security.py::wrap_external_content()` wraps **all** external input
(conversation history, scheduled-task prompts, meeting transcripts, deferred
injections) in a single uniform marker — uniform so the model can't infer
differing trust levels from differing markers. Use it for any new external data
source. Thread/channel names that reach the prompt are also escaped against
prompt injection.

### LLM-as-judge audit (`lib/audit_judge/`)

A per-session judge harness: a fresh-context judge (Haiku-class) is dispatched
via the Agent tool to score the session against a rubric. The package owns prompt
construction (`prompt.py`, the `_RUBRIC` string is the single source of truth),
verdict parsing (`judge.py`), batch iteration (`run_batch.py`), and aggregation
(`aggregate.py`); the caller owns the Agent tool calls. A `claude -p` subprocess
is **not** a supported dispatch path (≈8× slower/costlier). Input is the
compressed session timeline from `lib/session_transcript.py`.

---

## 10. Sandboxing (Linux, `sandbox.enabled: true`)

Each session runs in a `systemd-run --pipe` transient unit
(`claude-session-<id>.service`). `--pipe` (not `--scope`) is required for the
systemd security properties to take effect, but it does **not** inherit the
parent environment, so every needed env var is forwarded explicitly via
`--setenv`.

- **Prompt files, not CLI args.** Newlines in CLI args corrupt the transient
  `.service` INI (lines become bogus section headers), so prompts are written to
  `.prompt` / `.system_prompt` and read via `--append-system-prompt-file` and a
  stdin redirect (`-p < file`). Never use `$(cat …)` expansion — large threads
  can exceed Linux `MAX_ARG_STRLEN` (128 KB).
- **Never forward** `HOME`, `USER`, `LOGNAME`, `SHELL`, `PWD`, `OLDPWD`. Setting
  `HOME` while running as the sandbox uid triggers Claude Code's HOME/UID
  mismatch detection and causes a **silent exit 0**. systemd sets `HOME` from
  `/etc/passwd`, which is correct. Likewise never forward env vars containing
  newlines (same INI corruption).
- **Filesystem isolation.** `ProtectSystem=strict`, `ProtectHome=read-only`,
  `NoNewPrivileges`, `PrivateTmp`. `TemporaryFileSystem=PROJECT_ROOT:ro` hides
  the whole project, then `BindReadOnlyPaths` re-exposes only what MCP servers
  need (`lib/`, `tools/`, `.venv`, `pyproject.toml`, `uv.lock`,
  `.python-version`). `_writable_path_prop()` picks `BindPaths` for writable
  paths *under* the tmpfs (PROJECT_ROOT) and `ReadWritePaths` for paths
  *outside* it. A `ReadWritePaths` target that doesn't exist fails the unit with
  `226/NAMESPACE`, so only existing home paths are included.
- **Termination.** The `--pipe` wrapper PID doesn't propagate SIGTERM to the
  inner process; use the unit name + `systemctl stop` (then `terminate`/`kill`).
- **Read-only settings.** The merged `.claude/settings.json` is `0o444` so a
  session can't disable its own guards (§4).

When sandboxing is disabled (e.g. macOS dev), sessions run as plain subprocesses;
`sandbox_user_home`/`pwd.getpwnam` are Linux-only and gated on
`config.sandbox_enabled`.

---

## 11. Dashboard & HTTP API

`lib/http_server.py` + `static/` serve live session monitoring. Key endpoints:
`/sessions`, `/sessions/{id}` (GET with `?kill` or `DELETE` to terminate),
`/history`, `/scheduled` (+ `/scheduled/{id}`), `/memory`, `/memory/search`,
`/memory/stats`, `/memory/topics`, `/memory/entry/{id}`, `/chat/channels`,
`/chat/users`, `/events`, `/stats/daily`, `/health`.

- `/scheduled` returns **503** until APScheduler has started — external API
  consumers should retry during listener restarts.
- `session_stats()` is the only valid token/cost shape. Never derive cost from
  raw `log_state` token fields; the SDK `result_data` overrides the accumulators
  (`total_cost_usd` is preferred over `cost_usd`). Live endpoints pass
  `is_live=True` (populates `last_turn_context`/`context_limit`); session-end
  recorders use `is_live=False`.

---

## 12. Meeting-transcript Routing (optional)

`lib/transcript_poller.py` + `lib/channel_index.py` poll a drive for new meeting
transcripts and route each to the most relevant channel/thread. Candidate
selection uses an LLM with the channel index ("context index") and meeting
metadata; an authoritative override exists when a calendar event carries an
explicit origin-channel hint. The full transcript content is wrapped
(`wrap_external_content`) and passed into the session prompt — the agent does not
read the source document but has its id for manual lookup. `spawn_session`
swallows failures, so the poller checks `active_sessions` post-call to detect a
failed spawn, records a marker so dedup blocks retries, and notifies the admin
once. Persistent poller cursors live in the `poller_state` key-value table in
`session_history.db`; `is_trigger_processed()` deduplicates before spawning.

---

## 13. Configuration

- `config/config.yaml` — runtime config (concurrency caps, timezone, sandbox,
  paths, model/CLI flags, access control). Loaded by `lib/config.py`.
- `config/system_prompt.md` — the templated system prompt (`{bot_name}`,
  optional `{the_index}` context-index slot).
- `config/oauth.yaml` — OAuth tokens. Token edits take effect on the **next**
  session spawn (no restart needed). Per-token rate-limit state (`_rate_limited`)
  is in-memory and cleared on restart; `load_auth_with_email()` returns no token
  when all are limited, and `spawn_session` bails early.
- Dependencies are managed with `uv` (`pyproject.toml` / `uv.lock`).

---

## 14. Footguns Cheat-Sheet

- **Don't remove the workspace `.git/` dir** — it silently disables all session
  settings and hooks.
- **Don't make `.claude/settings.json` writable** — a session could strip its
  guards. Grants belong in `settings.local.json`.
- **Don't symlink** `.claude/{agents,skills,commands}` — leaks `PROJECT_ROOT`.
- **Don't call one `@mcp.tool()` from another** — extract a helper.
- **Don't add `maestro`/`chat` to `.mcp.json`** — they're injected at runtime
  and would be overridden.
- **Don't lower `CLAUDE_CODE_STREAM_CLOSE_TIMEOUT`** without lowering
  `stale_seconds` (floor 600s), or the watchdog kills live sessions.
- **Release `init_semaphore` before `drain_queue()`** — or the monitor thread
  self-deadlocks.
- **Set `DISPLAY_TIMEZONE` in both** the subprocess env and the `mcp.json` env.
- **New SQLite connections** must set WAL + `busy_timeout`.
- **`--verbose` is required** with `--output-format stream-json` (CLI quirk).
- **`--setting-sources 'project'`** — user-scope `~/.claude/` config does not
  apply; everything must live in the workspace `.claude/`.
- **Sync the sensitive-var lists** — `lib/sensitive_env_vars.py` and the inline
  copy in `guard_env_dump.py` are enforced equal by a test.

---

## 15. Operations Quick Reference

- **Find sessions:** sandbox/Linux: `systemctl list-units 'claude-session-*'`;
  no sandbox/macOS: `pgrep -lf claude`.
- **Terminate a session:** `DELETE /sessions/{id}`, `GET /sessions/{id}?kill`,
  or the dashboard's `?session={id}&kill`.
- **Recover session logs after a crash:** `python -m lib.recover_orphans`.
- **Backfill memory:** `python -m lib.memory backfill [--embeddings]`.
- **Run the test suite:** `pytest`. **Lint:** `ruff check`.
