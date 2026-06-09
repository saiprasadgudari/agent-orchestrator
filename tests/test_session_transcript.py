"""Tests for session_transcript.py — compressed per-session artifacts.

Covers the timeline extractor's core behaviors: kind classification,
post-end orphan detection, user-message extraction from listen results,
wall-clock interpolation, and rendering format.
"""

from __future__ import annotations

import json

from lib.session_transcript import (
    SessionMeta,
    TimelineEvent,
    TriggerMessage,
    render,
    timeline,
)


def _meta(started: float = 1_000_000.0, ended: float | None = 1_003_600.0) -> SessionMeta:
    return SessionMeta(
        session_id=1,
        stream="llms-admin",
        topic="executive",
        user_email="admin@example.com",
        model="claude-opus-4-7",
        started_at=started,
        ended_at=ended,
        duration_s=(ended - started) if ended else None,
        exit_reason="clean",
        total_cost_usd=0.42,
    )


def _ev(kind: str, turn: int, **extra: object) -> dict[str, object]:
    base: dict[str, object] = {"kind": kind, "turn": turn, "ts": 1_000_000.0}
    base.update(extra)
    return base


# ── timeline extraction ─────────────────────────────────────────────


def test_maestro_reply_surface_verbatim() -> None:
    events = [
        _ev(
            "tool_use",
            turn=1,
            name="mcp__chat__reply",
            tool_use_id="t1",
            input=json.dumps({"content": "Hello Admin"}),
        )
    ]
    rows = timeline(events, _meta())
    assert len(rows) == 1
    assert rows[0].kind == "maestro"
    assert rows[0].text == "Hello Admin"
    assert rows[0].tool_name == "mcp__chat__reply"


def test_silent_tools_dropped() -> None:
    events = [
        _ev("tool_use", turn=1, name="mcp__chat__add_reaction", tool_use_id="t1", input="{}"),
        _ev("tool_use", turn=2, name="mcp__chat__typing", tool_use_id="t2", input="{}"),
        _ev("tool_use", turn=3, name="mcp__chat__set_context", tool_use_id="t3", input="{}"),
    ]
    assert timeline(events, _meta()) == []


def test_thinking_blocks_kept() -> None:
    events = [
        _ev("text", turn=3, subkind="thinking", text="Let me reason about this."),
        _ev("text", turn=4, subkind="response", text="Actually, let me verify first."),
    ]
    rows = timeline(events, _meta())
    assert [r.kind for r in rows] == ["thinking", "thinking"]
    assert rows[0].text.startswith("Let me reason")


def test_user_msgs_extracted_from_listen() -> None:
    listen_content = (
        'New messages:\n\n<msg user="Admin Ragland" id="123">'
        "What's the mission status?</msg>\n"
        '<msg user="Jordan Lee" id="124">second question</msg>'
    )
    events = [
        _ev("tool_use", turn=5, name="mcp__chat__listen", tool_use_id="t5", input="{}"),
        _ev(
            "tool_result",
            turn=5,
            tool_use_id="t5",
            tool_name="mcp__chat__listen",
            is_error=False,
            content=listen_content,
        ),
    ]
    rows = timeline(events, _meta())
    assert [r.kind for r in rows] == ["user", "user"]
    assert rows[0].actor == "Admin Ragland"
    assert rows[0].text == "What's the mission status?"
    assert rows[1].actor == "Jordan Lee"


def test_self_messages_skipped_in_listen() -> None:
    content = '<msg user="Maestro" id="1">ack</msg><msg user="Admin Ragland" id="2">ok</msg>'
    events = [
        _ev("tool_use", turn=5, name="mcp__chat__listen", tool_use_id="t5", input="{}"),
        _ev("tool_result", turn=5, tool_use_id="t5", tool_name="mcp__chat__listen",
            is_error=False, content=content),
    ]
    rows = timeline(events, _meta())
    assert len(rows) == 1
    assert rows[0].actor == "Admin Ragland"


def test_end_session_marker_and_orphan_capture() -> None:
    events = [
        _ev("tool_use", turn=10, name="mcp__chat__reply", tool_use_id="t10",
            input=json.dumps({"content": "final reply"})),
        _ev("tool_use", turn=11, name="mcp__chat__end_session", tool_use_id="t11",
            input=json.dumps({"message": ""})),
        _ev("text", turn=12, subkind="response",
            text="Post-end debrief: rescued the bug, shipped the fix."),
    ]
    rows = timeline(events, _meta())
    kinds = [r.kind for r in rows]
    assert "end_session" in kinds
    assert "post_end" in kinds
    orphan = next(r for r in rows if r.kind == "post_end")
    assert "rescued the bug" in orphan.text


def test_tool_error_flagged() -> None:
    events = [
        _ev("tool_use", turn=3, name="Bash", tool_use_id="tb",
            input=json.dumps({"command": "false", "description": "fail"})),
        _ev("tool_result", turn=3, tool_use_id="tb", tool_name="Bash",
            is_error=True, content="exit 1: command failed"),
    ]
    rows = timeline(events, _meta())
    err = [r for r in rows if r.kind == "tool_error"]
    assert len(err) == 1
    assert "command failed" in err[0].text


# ── timestamp interpolation ─────────────────────────────────────────


def test_wall_clock_interpolated_for_completed_session() -> None:
    # Session spans 1h (3600s). Turn 50 of 100 → ~halfway.
    meta = _meta(started=1_000_000.0, ended=1_003_600.0)
    events = [
        _ev("text", turn=1, subkind="response", text="start"),
        _ev("text", turn=50, subkind="response", text="mid"),
        _ev("text", turn=100, subkind="response", text="end"),
    ]
    rows = timeline(events, meta)
    offsets = [r.offset_s for r in rows]
    assert offsets[0] < offsets[1] < offsets[2]
    assert 1700 <= offsets[1] <= 1900  # ~mid of 3600s
    assert 3550 <= offsets[2] <= 3650


def test_wall_clock_raw_ts_used_for_live_session() -> None:
    # Live session = no ended_at. ts is trusted as wall-clock.
    meta = _meta(started=1_000_000.0, ended=None)
    events = [
        _ev("text", turn=1, subkind="response", text="x", ts=1_000_060.0),
    ]
    rows = timeline(events, meta)
    assert rows[0].offset_s == 60.0


# ── rendering ───────────────────────────────────────────────────────


def test_render_header_includes_metadata() -> None:
    out = render(_meta(), [])
    assert "[1]" in out                         # session id
    assert "#llms-admin>executive" in out        # stream>topic
    assert "admin@example.com" in out   # user
    assert "duration 3600s" in out              # duration
    assert "---END---" in out                   # terminator
    # Deliberately omitted: model, cost, exit_reason
    assert "claude-opus" not in out
    assert "0.42" not in out
    assert "exit" not in out


def test_render_turn_mode_stable_prefix() -> None:
    ev = TimelineEvent(turn=7, ts_iso="", offset_s=42.0, kind="thinking",
                       actor="maestro", text="x")
    out = render(_meta(), [ev], mode="turn")
    assert "[T007]" in out


def test_render_offset_mode() -> None:
    ev = TimelineEvent(turn=1, ts_iso="", offset_s=65.0, kind="thinking",
                       actor="maestro", text="x")
    out = render(_meta(), [ev], mode="offset")
    assert "[+01m05s]" in out


def test_render_wall_mode_hhmmss_prefix() -> None:
    # started_at = 1_000_000 → wall 1970-01-12 06:46:40 UTC.
    # In Pacific (UTC-8 back then) that renders as 22:46:40 the day before.
    ev = TimelineEvent(turn=0, ts_iso="2026-04-24T11:37:50-07:00",
                       offset_s=0.0, kind="init", actor="", text="m")
    out = render(_meta(), [ev], mode="wall")
    assert "[11:37:50]" in out


def test_tool_rows_have_no_description_noise() -> None:
    """Tool calls are punctuation, not substance — name only, no description."""
    events = [
        _ev("tool_use", turn=2, name="Bash", tool_use_id="tb",
            input=json.dumps({"command": "ls -la", "description": "List files"})),
        _ev("tool_use", turn=4, name="Read", tool_use_id="tr",
            input=json.dumps({"file_path": "/etc/secrets.conf"})),
    ]
    rendered = render(_meta(), timeline(events, _meta()))
    assert "List files" not in rendered
    assert "/etc/secrets.conf" not in rendered
    assert "tool> bash" in rendered
    assert "tool> read" in rendered


def test_trigger_message_prepended_as_user_row() -> None:
    meta = _meta(started=1_000_000.0, ended=1_000_050.0)
    trig = TriggerMessage(
        sender="Christopher Riedel",
        content="@**Maestro** can you remind me to recheck this flight at 8pm?",
        ts=1_000_000.0 - 2.0,
        message_id=12345,
    )
    events = [
        _ev("tool_use", turn=1, name="mcp__chat__reply", tool_use_id="t1",
            input=json.dumps({"content": "gg — scheduling"})),
    ]
    rows = timeline(events, meta, trigger=trig)
    assert rows[0].kind == "user"
    assert rows[0].actor == "Christopher Riedel"
    assert "remind me to recheck" in rows[0].text
    assert rows[0].turn == 0
    # Maestro reply should follow.
    assert rows[1].kind == "maestro"


def test_compression_drops_tool_io_noise() -> None:
    """Rendered output should omit tool_result bodies (the bulk of raw log)."""
    events: list[dict[str, object]] = []
    for turn in range(1, 50):
        events.append(_ev("text", turn=turn, subkind="thinking", text="step"))
        events.append(_ev("tool_use", turn=turn, name="Bash", tool_use_id=f"t{turn}",
                          input=json.dumps({"command": "ls", "description": "list"})))
        # Large tool_result body — the noise stream_filter is designed to drop.
        events.append(_ev("tool_result", turn=turn, tool_use_id=f"t{turn}",
                          tool_name="Bash", is_error=False, content="X" * 5000))
    raw_bytes = sum(len(json.dumps(e, default=str)) for e in events)
    rendered = render(_meta(), timeline(events, _meta()))
    # Tool-result bodies alone are >245KB → rendered must be far below raw.
    assert len(rendered) < raw_bytes * 0.1
