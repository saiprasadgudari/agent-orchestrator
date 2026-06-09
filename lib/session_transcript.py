"""Compressed per-session transcript artifact.

Produces a token-efficient, human-readable timeline of a session:
trigger message, thinking blocks, chat outputs (verbatim), tool
pointers (name only), end-session marker, post-end orphan text.

Target compression: 5-15% of raw log bytes. Input format for defensive
judges, the introspection pipeline, and hand-reads.

Entry points
------------
- ``extract_from_data(session_row, events)`` — from pre-loaded data
  (cache_events output, pipeline frames, SessionEnd hook self-data).
- ``extract(session_id)`` — fetches from the dashboard API first,
  then delegates to ``extract_from_data``.
- ``timeline(events, meta)`` + ``render(meta, events)`` — pure
  transforms on already-structured data.

CLI
---
    python -m lib.session_transcript --session-id 18054
    python -m lib.session_transcript --session-id 18054 --format json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

_DASHBOARD_BASE: str = __import__("os").environ.get(
    "DASHBOARD_BASE_URL", "http://localhost:8150"
)


PACIFIC = ZoneInfo("America/Los_Angeles")

# Messages from other users arrive embedded in chat tool results.
_MSG_RE = re.compile(r'<msg user="([^"]+)"[^>]*>(.*?)</msg>', re.DOTALL)

# Tools whose input is user-facing chat output — keep content verbatim.
_OUTPUT_SURFACE = frozenset({
    "mcp__chat__reply",
    "mcp__chat__send_message",
    "mcp__chat__send_direct_message",
    "mcp__chat__edit_message",
    "mcp__chat__upload_file",
})

# Tools we always drop entirely — no reasoning signal.
_SILENT_TOOLS = frozenset({
    "mcp__chat__add_reaction",
    "mcp__chat__remove_reaction",
    "mcp__chat__typing",
    "mcp__chat__stop_typing",
    "mcp__chat__set_context",
    "mcp__chat__listen",  # listen returns get tagged via user_msg extraction
    "ToolSearch",          # deferred schema fetches, pure plumbing
})

# One-line pointers for tools we acknowledge but don't expand.
_TOOL_POINTERS = {
    "Bash": "bash",
    "Read": "read",
    "Edit": "edit",
    "Write": "write",
    "Grep": "grep",
    "Glob": "glob",
    "Agent": "agent",
    "WebSearch": "websearch",
    "WebFetch": "webfetch",
}


@dataclass
class TimelineEvent:
    """One row in the compressed session timeline."""

    turn: int
    ts_iso: str          # ISO-8601 with offset, interpolated if needed
    offset_s: float      # seconds since session start
    kind: str            # user | thinking | maestro | tool | tool_error | end_session | post_end | init
    actor: str = ""      # user email / "maestro" / tool name
    text: str = ""       # content (truncated per caller preference)
    tool_name: str = ""  # for tool / tool_error / maestro (original MCP/builtin name)


@dataclass
class SessionMeta:
    """Header metadata for a compressed transcript."""

    session_id: int
    stream: str
    topic: str
    user_email: str
    model: str
    started_at: float
    ended_at: float | None
    duration_s: float | None
    exit_reason: str
    total_cost_usd: float | None
    trigger_type: str = ""
    trigger_message_id: int | None = None


@dataclass
class TriggerMessage:
    """The inbound chat message that kicked the session off."""

    sender: str
    content: str
    ts: float
    message_id: int


# ─────────────────────────── Fetchers ───────────────────────────


def fetch_session(session_id: int, *, base: str = _DASHBOARD_BASE) -> tuple[SessionMeta, list[dict[str, Any]]]:
    """Pull session metadata + parsed events from the listener dashboard.

    Metadata comes from paginating ``/history`` (same approach as
    ``cache_events``). Events come from ``/history/{id}/events``.
    For pre-loaded data, use ``extract_from_data`` instead.
    """
    row = _scan_history_for_id(session_id, base=base)
    events_url = f"{base}/history/{session_id}/events"
    with urllib.request.urlopen(events_url, timeout=60) as resp:
        events_raw = resp.read()
    events = json.loads(events_raw).get("events", [])
    return _meta_from_row(row), events


def _scan_history_for_id(session_id: int, *, base: str, max_pages: int = 200) -> dict[str, Any]:
    """Find a session row by numeric DB id via paginated /history."""
    offset = 0
    pages = 0
    while offset < 100_000 and pages < max_pages:
        url = f"{base}/history?offset={offset}"
        with urllib.request.urlopen(url, timeout=30) as resp:
            page = json.loads(resp.read()).get("sessions", [])
        if not page:
            break
        for row in page:
            if row.get("id") == session_id:
                return row
        offset += len(page)
        pages += 1
    raise ValueError(f"session id {session_id} not found in /history (scanned {pages} pages)")


def _meta_from_row(row: dict[str, Any]) -> SessionMeta:
    return SessionMeta(
        session_id=int(row.get("id") or row.get("session_id") or 0),
        stream=row.get("stream", "") or "",
        topic=row.get("topic", "") or "",
        user_email=row.get("user_email", "") or "",
        model=row.get("model", "") or "",
        started_at=float(row.get("started_at") or 0.0),
        ended_at=float(row["ended_at"]) if row.get("ended_at") is not None else None,
        duration_s=float(row["duration_s"]) if row.get("duration_s") is not None else None,
        exit_reason=row.get("exit_reason", "") or "",
        total_cost_usd=float(row["total_cost_usd"]) if row.get("total_cost_usd") is not None else None,
        trigger_type=row.get("trigger_type", "") or "",
        trigger_message_id=int(row["trigger_message_id"]) if row.get("trigger_message_id") else None,
    )


# ─────────────────────────── Trigger message fetch ───────────────────────────


def fetch_trigger_message(
    message_id: int,
    *,
    chat_store_path: str | None = None,
) -> TriggerMessage | None:
    """Pull the inbound message that triggered a session from the chat store.

    Returns ``None`` on any failure (missing store, message not found);
    callers should render a placeholder row instead.
    """
    try:
        import os

        from lib.chat import get_adapter

        if chat_store_path:
            os.environ["CHAT_STORE_PATH"] = chat_store_path
        adapter = get_adapter()
        msg = adapter.message(message_id)
        if msg is None:
            return None
        return TriggerMessage(
            sender=msg.sender_name or "?",
            content=msg.text or "",
            ts=float(msg.ts or 0.0),
            message_id=int(msg.id or message_id),
        )
    except Exception:
        return None


# ─────────────────────────── Timeline extraction ───────────────────────────


def timeline(
    events: list[dict[str, Any]],
    meta: SessionMeta,
    *,
    max_text_chars: int = 2000,
    trigger: TriggerMessage | None = None,
) -> list[TimelineEvent]:
    """Compress raw events into a structured timeline spine.

    If ``trigger`` is provided, it is prepended as a ``user`` row at T0
    so downstream judges can see what the session was asked to do —
    otherwise @mention and scheduled-task sessions appear to start
    with the agent acting unilaterally.
    """
    out: list[TimelineEvent] = []
    if trigger is not None:
        out.append(TimelineEvent(
            turn=0,
            ts_iso=_iso(trigger.ts) if trigger.ts else _iso(meta.started_at),
            offset_s=max(0.0, (trigger.ts or meta.started_at) - meta.started_at),
            kind="user",
            actor=trigger.sender,
            text=(trigger.content or "")[:max_text_chars],
        ))
    if not events:
        return out

    # Max turn for interpolation fallback.
    max_turn = max((e.get("turn") or 0) for e in events) or 1
    end_turn_seen: int | None = None
    id_to_tool: dict[str, str] = {}

    for e in events:
        kind = e.get("kind")
        turn = int(e.get("turn") or 0)
        ts_iso, offset_s = _ts_for_event(e, meta, turn, max_turn)

        if kind == "session_init":
            out.append(TimelineEvent(
                turn=turn, ts_iso=ts_iso, offset_s=offset_s,
                kind="init", actor="", text=(e.get("model") or "").strip(),
            ))
            continue

        if kind == "text":
            text = (e.get("text") or "").strip()
            if not text:
                continue
            if end_turn_seen is not None and turn > end_turn_seen:
                out.append(TimelineEvent(
                    turn=turn, ts_iso=ts_iso, offset_s=offset_s,
                    kind="post_end", actor="maestro",
                    text=text[:max_text_chars],
                ))
            else:
                # Both "thinking" and "response" subkinds map to thinking —
                # response text that isn't a reply() tool call is model
                # text that never reached chat (mid-session orphan).
                out.append(TimelineEvent(
                    turn=turn, ts_iso=ts_iso, offset_s=offset_s,
                    kind="thinking", actor="maestro",
                    text=text[:max_text_chars],
                ))
            continue

        if kind == "tool_use":
            name = e.get("name") or ""
            id_to_tool[e.get("tool_use_id") or ""] = name

            if name in _SILENT_TOOLS:
                # But still extract user_msgs from listen results via tool_result below
                continue

            if name.endswith("__end_session"):
                try:
                    inp = json.loads(e.get("input") or "{}")
                except json.JSONDecodeError:
                    inp = {}
                farewell = str(inp.get("message", ""))[:200]
                end_turn_seen = turn
                out.append(TimelineEvent(
                    turn=turn, ts_iso=ts_iso, offset_s=offset_s,
                    kind="end_session", actor="maestro", text=farewell,
                    tool_name=name,
                ))
                continue

            if name in _OUTPUT_SURFACE:
                content = _extract_reply_content(e)
                out.append(TimelineEvent(
                    turn=turn, ts_iso=ts_iso, offset_s=offset_s,
                    kind="maestro", actor="maestro",
                    text=content[:max_text_chars],
                    tool_name=name,
                ))
                continue

            # All other tools: bare pointer only. The judge evaluates on
            # conversation plus reasoning, not on what tools ran — so tool
            # rows are punctuation, not substance.
            pointer = _TOOL_POINTERS.get(name, _short_tool_name(name))
            out.append(TimelineEvent(
                turn=turn, ts_iso=ts_iso, offset_s=offset_s,
                kind="tool", actor=pointer, text="",
                tool_name=name,
            ))
            continue

        if kind == "tool_result":
            tool_name = id_to_tool.get(e.get("tool_use_id") or "", e.get("tool_name") or "")

            if e.get("is_error"):
                preview = str(e.get("content", ""))[:300]
                out.append(TimelineEvent(
                    turn=turn, ts_iso=ts_iso, offset_s=offset_s,
                    kind="tool_error", actor=_short_tool_name(tool_name),
                    text=preview, tool_name=tool_name,
                ))
                continue

            # Pull inbound user messages out of listen / get_messages results.
            if tool_name.endswith("__listen") or tool_name.endswith("__get_messages"):
                content = str(e.get("content", ""))
                for m in _MSG_RE.finditer(content):
                    user, text = m.group(1), m.group(2).strip()
                    if user.lower() == "maestro":
                        continue  # self-echo
                    out.append(TimelineEvent(
                        turn=turn, ts_iso=ts_iso, offset_s=offset_s,
                        kind="user", actor=user,
                        text=text[:max_text_chars],
                    ))
                continue

        # compaction, unknown kinds: drop

    return out


# ─────────────────────────── Timestamp helpers ───────────────────────────


def _ts_for_event(
    e: dict[str, Any],
    meta: SessionMeta,
    turn: int,
    max_turn: int,
) -> tuple[str, float]:
    """Return (iso, offset_s) for this event.

    The log_parser stores ``ts=time.time()`` at parse time, so in a
    post-hoc batch parse every event carries the same ts (parse-time).
    For completed sessions we always interpolate by turn between
    ``started_at`` and ``ended_at`` — the resulting wall-clock is
    approximate but monotonic and far more useful than a flat stamp.
    For live sessions (no ended_at) we trust the ``ts`` field.
    """
    raw = e.get("ts")
    start = meta.started_at
    end = meta.ended_at

    if end is None and raw is not None and isinstance(raw, (int, float)) and start > 0:
        offset = max(0.0, float(raw) - start)
        return _iso(raw), offset

    if max_turn > 0 and end and end > start:
        frac = min(1.0, max(0.0, turn / max_turn))
        ts = start + frac * (end - start)
    elif start > 0:
        ts = start
    else:
        return "", 0.0
    return _iso(ts), max(0.0, ts - start)


def _iso(ts: float) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, tz=PACIFIC).isoformat(timespec="seconds")


# ─────────────────────────── Tool content helpers ───────────────────────────


def _extract_reply_content(e: dict[str, Any]) -> str:
    raw = e.get("input") or ""
    try:
        inp = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return str(raw)
    if not isinstance(inp, dict):
        return str(inp)
    for key in ("content", "text", "file_path", "message"):
        v = inp.get(key)
        if v:
            return str(v)
    return ""


def _short_tool_name(name: str) -> str:
    if not name:
        return "?"
    if name.startswith("mcp__"):
        return name.split("__", 2)[-1]
    return name


# ─────────────────────────── Rendering ───────────────────────────


def render(
    meta: SessionMeta,
    events: list[TimelineEvent],
    *,
    mode: str = "wall",  # "wall" | "offset" | "turn"
    max_text_chars: int = 2000,
) -> str:
    """Render the timeline as a human-readable compressed artifact.

    mode:
      wall   — [2026-04-23 22:14:03 PT] ...
      offset — [+02m43s] ...
      turn   — [T42] ...
    """
    lines: list[str] = [_header(meta)]
    for ev in events:
        prefix = _prefix(ev, mode)
        body = _event_body(ev, max_text_chars=max_text_chars)
        if body:
            lines.append(f"{prefix} {body}")
    lines.append("---END---")
    return "\n".join(lines)


def _header(meta: SessionMeta) -> str:
    """Minimal header. Extra metadata (model/cost/exit) deliberately
    omitted — it biases judges toward "this cost a lot, must be important"
    patterns without adding auditable signal. Dimensions that matter for
    a defensive read live in the body, not the header."""
    started = _iso(meta.started_at) if meta.started_at else "?"
    duration = f"{meta.duration_s:.0f}s" if meta.duration_s else "live"
    stream_topic = f"#{meta.stream}>{meta.topic}" if meta.stream else "?"
    user = meta.user_email or "?"
    return (
        f"[{meta.session_id}]\n"
        f"{stream_topic}  [{user}]\n"
        f"started {started}  duration {duration}"
    )


def _prefix(ev: TimelineEvent, mode: str) -> str:
    if mode == "wall" and ev.ts_iso:
        # Trim offset/seconds: "2026-04-23T22:14:03-07:00" → "22:14:03"
        try:
            dt = datetime.fromisoformat(ev.ts_iso)
            return f"[{dt.strftime('%H:%M:%S')}]"
        except ValueError:
            return f"[{ev.ts_iso[:19]}]"
    if mode == "offset":
        m, s = divmod(int(ev.offset_s), 60)
        return f"[+{m:02d}m{s:02d}s]"
    return f"[T{ev.turn:03d}]"


def _event_body(ev: TimelineEvent, *, max_text_chars: int) -> str:
    text = (ev.text or "").strip()
    if len(text) > max_text_chars:
        text = text[:max_text_chars] + "…"
    # Collapse multi-line text for tool rows; preserve for maestro/user/thinking.
    if ev.kind == "init":
        return f"--INIT-- model={text}"
    if ev.kind == "user":
        return f"{ev.actor}> {text}"
    if ev.kind == "thinking":
        return f"thinking> {text}"
    if ev.kind == "maestro":
        tag = ev.tool_name.rsplit("__", 1)[-1] if ev.tool_name else "reply"
        return f"maestro ({tag})> {text}"
    if ev.kind == "tool":
        return f"tool> {ev.actor}"
    if ev.kind == "tool_error":
        first = text.splitlines()[0] if text else ""
        return f"!!ERR {ev.actor}: {first}"
    if ev.kind == "end_session":
        return f"[end_session]{(' msg=' + repr(text)) if text else ''}"
    if ev.kind == "post_end":
        return f"post-end> {text}"
    return ""


# ─────────────────────────── Convenience + CLI ───────────────────────────


def extract_from_data(
    session_row: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    chat_store_path: str | None = None,
    skip_trigger: bool = False,
) -> tuple[SessionMeta, list[TimelineEvent]]:
    """Build a compressed timeline from pre-loaded session data.

    Use this when the caller already has the session metadata dict and
    raw events list — e.g. from ``cache_events`` output, the introspection
    pipeline, or a dying session's own state. No dashboard HTTP calls.

    Note: unless ``skip_trigger=True``, sessions with a
    ``trigger_message_id`` will still hit the chat API to fetch the
    trigger message text. Pass ``skip_trigger=True`` for fully offline
    batch operations.
    """
    meta = _meta_from_row(session_row)
    return _extract_inner(meta, events, chat_store_path=chat_store_path, skip_trigger=skip_trigger)


def extract(
    session_id: int,
    *,
    base: str = _DASHBOARD_BASE,
    chat_store_path: str | None = None,
    skip_trigger: bool = False,
) -> tuple[SessionMeta, list[TimelineEvent]]:
    """Fetch from the dashboard API, then build a compressed timeline.

    For pre-loaded data (cached events, pipeline frames, SessionEnd
    hook), use ``extract_from_data`` instead.
    """
    meta, raw_events = fetch_session(session_id, base=base)
    return _extract_inner(meta, raw_events, chat_store_path=chat_store_path, skip_trigger=skip_trigger)


def _extract_inner(
    meta: SessionMeta,
    raw_events: list[dict[str, Any]],
    *,
    chat_store_path: str | None = None,
    skip_trigger: bool = False,
) -> tuple[SessionMeta, list[TimelineEvent]]:
    trig: TriggerMessage | None = None
    if not skip_trigger:
        if meta.trigger_message_id:
            trig = fetch_trigger_message(meta.trigger_message_id, chat_store_path=chat_store_path)
        if trig is None:
            trig = _synthesize_trigger(meta)
    return meta, timeline(raw_events, meta, trigger=trig)


def _synthesize_trigger(meta: SessionMeta) -> TriggerMessage | None:
    """Produce a synthetic trigger row for sessions lacking a chat trigger.

    Scheduled / loop / autonomous sessions have no inbound message; the
    listener fires them from a cron-like prompt. We don't have that
    prompt here, but the trigger_type alone gives the judge the context
    it needs to read the session correctly ("this ran because it was
    scheduled, not because the agent decided to").
    """
    t = (meta.trigger_type or "").strip()
    if not t:
        return None
    label = {
        "scheduled": "scheduled task fired",
        "scheduled_stream": "scheduled task fired in stream",
        "scheduled_dm": "scheduled task fired via DM",
        "loop": "/loop iteration",
        "autonomous_loop": "autonomous loop iteration",
        "cron": "cron trigger",
    }.get(t, f"{t} trigger")
    return TriggerMessage(
        sender="system",
        content=f"[{label}]",
        ts=meta.started_at,
        message_id=0,
    )


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Extract compressed session transcript.")
    ap.add_argument("--session-id", type=int, required=True)
    ap.add_argument("--base", default=_DASHBOARD_BASE)
    ap.add_argument("--format", choices=["text", "json"], default="text")
    ap.add_argument("--mode", choices=["wall", "offset", "turn"], default="wall")
    ap.add_argument("--max-chars", type=int, default=2000)
    ap.add_argument("--store", help="Path to the chat store (defaults to ./data/chat.db).")
    ap.add_argument("--skip-trigger", action="store_true",
                    help="Don't fetch the inbound trigger message.")
    ap.add_argument("--out", help="Write to file instead of stdout.")
    args = ap.parse_args(argv)

    meta, events = extract(
        args.session_id,
        base=args.base,
        chat_store_path=args.store,
        skip_trigger=args.skip_trigger,
    )
    if args.format == "json":
        payload = {"meta": asdict(meta), "events": [asdict(e) for e in events]}
        buf = json.dumps(payload, indent=2, default=str)
    else:
        buf = render(meta, events, mode=args.mode, max_text_chars=args.max_chars)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(buf)
        print(f"wrote {len(buf):,} chars to {args.out}", file=sys.stderr)
    else:
        print(buf)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
