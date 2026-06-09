"""Incremental JSONL parser for Claude Code session logs.

Parses ``stream-json`` output from Claude Code, tracking token usage,
tool call chain, cache efficiency, and recent events.  Uses an
offset-based cache so repeated reads only process new bytes.

Thread-safety: module-level ``_cache_lock`` guards ``_log_cache``.
The HTTP server uses ThreadingHTTPServer, so the lock is load-bearing
for concurrent ``/sessions`` requests that parse the same log file.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

# ── Data structures ──────────────────────────────────────────────────

MAX_RECENT_EVENTS = 10_000
MAX_TOOL_CHAIN = 10_000
MAX_READ_BYTES = 512 * 1024  # 512 KB per incremental read
MAX_FULL_READ_BYTES = 50 * 1024 * 1024  # 50 MB cap for full-file parses


@dataclass
class SessionLogState:
    """Accumulated state from incrementally parsing a session log."""

    file_offset: int = 0
    turn_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    model: str = ""
    tool_chain: list[str] = field(default_factory=list)
    tool_errors: int = 0
    last_activity_ts: float = 0.0
    is_listening: bool = False
    last_thinking: str = ""
    last_thinking_ts: float = 0.0
    recent_events: deque[dict[str, Any]] = field(
        default_factory=lambda: deque(maxlen=MAX_RECENT_EVENTS)
    )
    result_data: dict[str, Any] = field(default_factory=dict)
    # Persisted across incremental chunks so tool_result can find its tool_name
    # even when the tool_use was in a previous chunk.
    _id_to_name: dict[str, str] = field(default_factory=dict)
    # Dedup: Claude Code emits multiple assistant lines per API turn (text +
    # tool_use split) with identical usage.  Track last message.id to skip dupes.
    _last_assistant_msg_id: str = ""

    # ── Context window tracking ────────────────────────────────────
    last_turn_context: int = 0   # input context tokens from the most recent turn
    peak_context: int = 0         # max context across all turns


# ── Pricing (per 1M tokens, USD) ─────────────────────────────────────
# Claude Code uses discounted pricing vs the public API.
# Values reflect the rates applied by the Claude Code SDK.
MODEL_PRICING: dict[str, dict[str, float]] = {
    "claude-opus-4-8": {
        "input": 5.0, "output": 25.0,
        "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-opus-4-7": {
        "input": 5.0, "output": 25.0,
        "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-opus-4-6": {
        "input": 5.0, "output": 25.0,
        "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-opus-4-5": {
        "input": 5.0, "output": 25.0,
        "cache_write": 6.25, "cache_read": 0.50,
    },
    "claude-sonnet-4-6": {
        "input": 1.0, "output": 5.0,
        "cache_write": 1.25, "cache_read": 0.10,
    },
    "claude-haiku-4-5": {
        "input": 0.25, "output": 1.25,
        "cache_write": 0.30, "cache_read": 0.025,
    },
}
_DEFAULT_PRICING = MODEL_PRICING["claude-opus-4-6"]


@lru_cache(maxsize=16)
def _model_pricing(model: str) -> dict[str, float]:
    """Return pricing dict for a model name, falling back to Opus 4.6."""
    for key in MODEL_PRICING:
        if key in model:
            return MODEL_PRICING[key]
    return _DEFAULT_PRICING


def estimate_cost(state: SessionLogState) -> float:
    """Estimate session cost from cumulative token counts."""
    p = _model_pricing(state.model)
    return (
        state.input_tokens / 1e6 * p["input"]
        + state.cache_creation_tokens / 1e6 * p["cache_write"]
        + state.cache_read_tokens / 1e6 * p["cache_read"]
        + state.output_tokens / 1e6 * p["output"]
    )


# 1M-context models. Add new entries as Anthropic ships them.
_ONE_MEG_MODELS: tuple[str, ...] = ("opus-4-8", "opus-4-7", "opus-4-6", "sonnet-4-6")


def context_limit_for_model(model: str) -> int:
    """Return the context window limit for a given model name."""
    if any(k in model for k in _ONE_MEG_MODELS):
        return 1_000_000
    return 200_000


def session_stats(log_state: SessionLogState, *, is_live: bool = False) -> dict:
    """Canonical session stats. Every endpoint calls this — one shape.

    Prefers SDK result_data (authoritative final tally) for tokens and cost,
    falling back to per-turn accumulation heuristics when unavailable.
    """
    rd = log_state.result_data

    # Tokens: prefer SDK final usage, fall back to per-turn accumulation
    usage = rd.get("usage") or {}
    sdk_in = usage.get("input_tokens")
    if sdk_in is not None:
        input_tokens = sdk_in
        output_tokens = usage.get("output_tokens", 0)
    else:
        input_tokens = log_state.input_tokens
        output_tokens = log_state.output_tokens

    # Cost: prefer SDK real cost, fall back to per-turn estimate
    # Use `is not None` — not `or` — because 0.0 is a valid SDK cost
    _total = rd.get("total_cost_usd")
    sdk_cost = _total if _total is not None else rd.get("cost_usd")
    if sdk_cost is not None:
        cost_usd, cost_is_estimate = sdk_cost, False
    else:
        est = estimate_cost(log_state)
        cost_usd = round(est, 4) if est > 0 else None
        cost_is_estimate = True

    return {
        "turns": log_state.turn_count,
        "tool_count": len(log_state.tool_chain),
        "tool_errors": log_state.tool_errors,
        "model": log_state.model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": log_state.cache_read_tokens,
        "cache_creation_tokens": log_state.cache_creation_tokens,
        "peak_context": log_state.peak_context,
        "last_turn_context": log_state.last_turn_context if is_live else 0,
        "context_limit": context_limit_for_model(log_state.model) if is_live else 0,
        "cost_usd": cost_usd,
        "cost_is_estimate": cost_is_estimate,
    }


# ── Tool truncation limits ───────────────────────────────────────────
# Conversation tools get higher limits because their content IS the message.
_CONVO_INPUT_TOOLS = frozenset({
    "mcp__chat__reply", "mcp__chat__send_message", "mcp__chat__send_direct_message",
})
def _tool_input_limit(tool_name: str) -> int:
    return 5000 if tool_name in _CONVO_INPUT_TOOLS else 2000


_MAX_TOOL_RESULT_LEN = 100_000


# ── Session log extraction helpers ───────────────────────────────────
def extract_claude_session_id(log_file: Path) -> str | None:
    """Read the first line of a stream-json log for Claude's internal session UUID.

    Claude Code emits an init event as the first JSONL line:
        {"type": "system", "subtype": "init", "session_id": "...", ...}
    This UUID is what ``claude --resume <id>`` needs.
    """
    try:
        with open(log_file) as f:
            first_line = f.readline()
        if not first_line:
            return None
        data = json.loads(first_line)
        if data.get("type") == "system" and data.get("subtype") == "init":
            return data.get("session_id") or None
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return None


def extract_init_tools(log_file: Path | str) -> list[str]:
    """Extract tool names from the system/init event in a session log."""
    try:
        with open(log_file, errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if data.get("type") == "system" and data.get("subtype") == "init":
                    return [t.get("name", "") for t in data.get("tools", [])]
    except Exception:
        pass
    return []


def extract_stream_topic_from_log(log_file: Path) -> tuple[str, str]:
    """Scan early JSONL lines for the first ``mcp__chat__set_context`` tool call.

    Returns ``(stream, topic)`` or ``("", "")`` if not found.

    Note: pre-injected mention sessions skip ``set_context()`` entirely,
    so this returns ``("", "")``.  Callers should fall back to
    ``metadata.json`` in the workspace directory.
    """
    try:
        with open(log_file) as f:
            for i, line in enumerate(f):
                if i >= 200:
                    break
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if data.get("type") != "assistant":
                    continue
                for block in data.get("message", {}).get("content", []):
                    if (
                        block.get("type") == "tool_use"
                        and block.get("name", "").endswith("set_context")
                    ):
                        inp = block.get("input", {})
                        return (inp.get("stream", ""), inp.get("topic", ""))
    except OSError:
        pass
    return ("", "")


def extract_workspace_path_from_log(log_file: Path) -> str:
    """Read the ``cwd`` field from the init event (first JSONL line).

    Returns the workspace path string or ``""``.
    """
    try:
        with open(log_file) as f:
            first_line = f.readline()
        if not first_line:
            return ""
        data = json.loads(first_line)
        if data.get("type") == "system" and data.get("subtype") == "init":
            return data.get("cwd", "")
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return ""


# ── Module-level cache ───────────────────────────────────────────────

_log_cache: dict[str, SessionLogState] = {}
_cache_lock = threading.Lock()
# Per-path locks prevent concurrent incremental parses of the same log file
# from double-counting tokens (ThreadingHTTPServer serves requests concurrently).
_path_locks: dict[str, threading.Lock] = {}


# ── Shared line-by-line parser ────────────────────────────────────────


def _parse_lines(
    lines: Iterable[str],
    state: SessionLogState,
    events: list | deque,
    id_to_name: dict[str, str],
    now: float,
) -> None:
    """Parse JSONL lines, mutating *state*, *events*, and *id_to_name* in place.

    This is the shared core of ``parse_log_incremental`` and
    ``parse_log_full``.  It handles every message type (system, assistant,
    user, result) identically — callers differ only in I/O and caching.
    """
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue

        msg_type = data.get("type")

        if msg_type == "system":
            subtype = data.get("subtype", "")
            # Only emit session_init for actual init events (not hooks/status/compact)
            if subtype == "init":
                state.model = data.get("model", "")
                mcp_servers = data.get("mcp_servers", [])
                tools_raw = data.get("tools", [])
                skills_raw = data.get("skills", [])
                skill_names = sorted({
                    (s if isinstance(s, str) else s.get("name", ""))
                    for s in skills_raw
                    if (isinstance(s, str) and s) or (isinstance(s, dict) and s.get("name"))
                })
                events.append({
                    "kind": "session_init",
                    "model": data.get("model", ""),
                    "version": data.get("claude_code_version", ""),
                    "mcp_servers": mcp_servers,
                    "tool_count": len(tools_raw),
                    "skill_count": len(skills_raw),
                    "skill_names": skill_names,
                    "turn": 0,
                    "ts": now,
                })
            elif subtype == "compact_boundary":
                meta = data.get("compact_metadata", {})
                events.append({
                    "kind": "compaction",
                    "pre_tokens": meta.get("pre_tokens", 0),
                    "trigger": meta.get("trigger", "auto"),
                    "turn": state.turn_count,
                    "ts": now,
                })

        elif msg_type == "assistant":
            state.last_activity_ts = now
            msg_id = data.get("message", {}).get("id", "")

            # Claude Code emits multiple assistant lines per API turn when
            # the response contains both text and tool_use blocks.  Each
            # line carries the full usage for that turn, so we skip token
            # accumulation on duplicate message IDs to avoid double-counting.
            is_dup = msg_id and msg_id == state._last_assistant_msg_id
            if msg_id:
                state._last_assistant_msg_id = msg_id
            if not is_dup:
                state.turn_count += 1

            # Token usage — track cache metrics separately
            usage = data.get("message", {}).get("usage") or data.get("usage") or {}
            if not is_dup:
                state.input_tokens += usage.get("input_tokens", 0)
                state.cache_read_tokens += usage.get("cache_read_input_tokens", 0)
                state.cache_creation_tokens += usage.get("cache_creation_input_tokens", 0)
                state.output_tokens += usage.get("output_tokens", 0)

            # Context window fill for this turn (all input-side tokens).
            # Use max() so split lines still update peak correctly.
            turn_ctx = (
                usage.get("input_tokens", 0)
                + usage.get("cache_read_input_tokens", 0)
                + usage.get("cache_creation_input_tokens", 0)
            )
            if turn_ctx > 0:
                state.last_turn_context = turn_ctx
                if turn_ctx > state.peak_context:
                    state.peak_context = turn_ctx

            if not state.model:
                state.model = data.get("message", {}).get("model", "")

            # Extract tool_use blocks and text from content
            content_blocks = data.get("message", {}).get("content", [])
            # Pre-scan: find last tool_use index for reasoning/response classification
            has_tool_use = any(b.get("type") == "tool_use" for b in content_blocks)
            last_tool_idx = max(
                (i for i, b in enumerate(content_blocks) if b.get("type") == "tool_use"),
                default=-1,
            ) if has_tool_use else -1
            for idx, block in enumerate(content_blocks):
                if block.get("type") == "tool_use":
                    tool_name = block.get("name", "")
                    tool_use_id = block.get("id", "")
                    if tool_use_id:
                        id_to_name[tool_use_id] = tool_name
                    if len(state.tool_chain) < MAX_TOOL_CHAIN:
                        state.tool_chain.append(tool_name)
                    # Serialize input args for timeline display
                    raw_input = block.get("input", {})
                    try:
                        input_str = json.dumps(raw_input, ensure_ascii=False)
                    except (TypeError, ValueError):
                        input_str = str(raw_input)
                    events.append({
                        "kind": "tool_use",
                        "name": tool_name,
                        "tool_use_id": tool_use_id,
                        "input": input_str[:_tool_input_limit(tool_name)],
                        "turn": state.turn_count,
                        "ts": now,
                    })
                    # Track listening state — last tool_use wins
                    state.is_listening = tool_name.endswith("listen")
                    if state.is_listening:
                        state.last_thinking = ""
                        state.last_thinking_ts = 0.0
                elif block.get("type") == "thinking":
                    thinking_text = block.get("thinking", "")
                    if thinking_text.strip():
                        events.append({
                            "kind": "text",
                            "subkind": "reasoning",
                            "text": thinking_text[:2000],
                            "turn": state.turn_count,
                            "ts": now,
                        })
                        state.last_thinking = thinking_text[:2000]
                        state.last_thinking_ts = now
                        state.is_listening = False
                elif block.get("type") == "text":
                    text = block.get("text", "")
                    if text.strip():
                        # Classify: "reasoning" if tool_use follows later, else "response"
                        followed_by_tool = has_tool_use and idx < last_tool_idx
                        subkind = "reasoning" if followed_by_tool else "response"
                        events.append({
                            "kind": "text",
                            "subkind": subkind,
                            "text": text[:2000],
                            "turn": state.turn_count,
                            "ts": now,
                        })
                        # Always set last_thinking on text — streaming
                        # splits text and tool_use into separate JSONL
                        # lines, so followed_by_tool is unreliable.
                        # Cleared when listen tool is called (idle state).
                        state.last_thinking = text[:2000]
                        state.last_thinking_ts = now
                        state.is_listening = False

        elif msg_type == "user":
            state.last_activity_ts = now
            for block in data.get("message", {}).get("content", []):
                if block.get("type") == "tool_result":
                    is_error = block.get("is_error", False)
                    if is_error:
                        state.tool_errors += 1
                    tool_use_id = block.get("tool_use_id", "")
                    tool_name = id_to_name.get(tool_use_id, "")
                    # Extract content preview from tool result
                    raw_content = block.get("content", "")
                    if isinstance(raw_content, list):
                        # Content blocks — grab first text block
                        for cb in raw_content:
                            if isinstance(cb, dict) and cb.get("type") == "text":
                                raw_content = cb.get("text", "")
                                break
                        else:
                            try:
                                raw_content = json.dumps(raw_content, ensure_ascii=False)
                            except (TypeError, ValueError):
                                raw_content = str(raw_content)
                    elif isinstance(raw_content, dict):
                        try:
                            raw_content = json.dumps(raw_content, ensure_ascii=False)
                        except (TypeError, ValueError):
                            raw_content = str(raw_content)
                    limit = _MAX_TOOL_RESULT_LEN
                    content_preview = str(raw_content)[:limit]
                    events.append({
                        "kind": "tool_result",
                        "tool_use_id": tool_use_id,
                        "tool_name": tool_name,
                        "is_error": is_error,
                        "content": content_preview,
                        "turn": state.turn_count,
                        "ts": now,
                    })

        elif msg_type == "result":
            state.last_activity_ts = now
            # Extract session result data for summary footer
            state.result_data = {
                k: data[k]
                for k in ("duration_ms", "num_turns", "total_cost_usd",
                           "usage", "cost_usd", "duration_api_ms")
                if k in data
            }


# ── Parsing ──────────────────────────────────────────────────────────


def parse_log_incremental(log_path: str) -> SessionLogState:
    """Parse new bytes from a session log file, returning accumulated state.

    On first call for a path, starts from byte 0.  Subsequent calls
    resume from the last offset, so only new data is processed.

    Thread-safe: a per-path lock ensures two concurrent HTTP requests
    for the same log file don't double-count tokens by parsing from
    the same offset simultaneously.
    """
    with _cache_lock:
        state = _log_cache.get(log_path)
        if state is None:
            state = SessionLogState()
            _log_cache[log_path] = state
        if log_path not in _path_locks:
            _path_locks[log_path] = threading.Lock()
        path_lock = _path_locks[log_path]

    with path_lock:
        try:
            with open(log_path) as f:
                f.seek(state.file_offset)
                chunk = f.read(MAX_READ_BYTES)
                new_offset = f.tell()
        except OSError:
            return state

        if not chunk:
            return state

        _parse_lines(chunk.splitlines(), state, state.recent_events, state._id_to_name, time.time())

        state.file_offset = new_offset
    return state


def parse_log_full(log_path: str) -> SessionLogState:
    """Parse an entire log file from scratch — no caching.

    Use this for completed/historic sessions where the full timeline is
    needed.  Unlike ``parse_log_incremental``, this never touches the
    module-level ``_log_cache`` and always reads the whole file.

    Caps reads at ``MAX_FULL_READ_BYTES`` (50 MB) to prevent OOM on
    pathological multi-hour sessions.  Uses an unbounded list for
    ``recent_events`` (instead of the capped deque) so that every event
    from every turn is preserved.
    """
    state = SessionLogState()
    # Replace the capped deque with an unbounded list for full parses
    all_events: list[dict[str, Any]] = []

    try:
        with open(log_path) as f:
            content = f.read(MAX_FULL_READ_BYTES)
            truncated = f.read(1) != ""
    except OSError:
        return state

    if not content:
        return state

    if truncated:
        import logging
        logging.getLogger(__name__).warning(
            "Log file truncated at %d MB: %s", MAX_FULL_READ_BYTES // (1024 * 1024), log_path
        )

    _parse_lines(content.splitlines(), state, all_events, {}, time.time())

    # Store all events on state for the caller
    state.recent_events = all_events  # type: ignore[assignment]
    return state


def evict_stale_cache(active_paths: set[str]) -> int:
    """Remove cache entries whose paths are no longer in the active set.

    Returns the number of evicted entries.
    """
    with _cache_lock:
        stale = [p for p in _log_cache if p not in active_paths]
        for p in stale:
            del _log_cache[p]
            _path_locks.pop(p, None)
        return len(stale)
