"""Manual backfill helper — for ad-hoc historical re-judging only.

The primary path is the live SessionEnd hook (one Agent dispatch per
session being closed). This module exists for the secondary use case of
re-judging old sessions when the rubric changes — you iterate over N
transcripts from a parent session and the parent dispatches each Agent
call directly.

Subagents cannot dispatch Agent tool calls (the harness is intentionally
non-recursive), so this is not a "batch driver" you can delegate to a
worker. The dispatch must happen at the parent's call site, which limits
batch size to whatever fits in one tool-use message.

A `claude -p` subprocess is NOT a supported alternative. It works because
nested sessions inherit auth via the environment, but it is roughly 8x
slower and 8x more expensive due to wrapper overhead per spawn. If a
backfill won't fit via parent Agent dispatch, scope it down — don't reach
for subprocess.

Public API:
    iter_jobs(...)      — yields (session_id, transcript, prompt) tuples
    write_verdict(...)  — parses an Agent reply and persists to disk
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

from lib.audit_judge.judge import parse_verdict
from lib.audit_judge.prompt import build as build_prompt
from lib.session_transcript import extract as extract_transcript
from lib.session_transcript import extract_from_data
from lib.session_transcript import render as render_transcript

__all__ = ["iter_jobs", "parse_verdict", "write_verdict"]


def iter_jobs(
    *,
    session_ids: list[int] | None = None,
    session_rows: list[dict] | None = None,
    events_dir: str | None = None,
    transcript_dir: str | None = None,
    out_dir: str,
    skip_existing: bool = True,
) -> Iterator[tuple[str, str, str]]:
    """Yield (session_id, transcript, judge_prompt) for each pending job.

    Three input modes (checked in priority order):
      1. ``transcript_dir`` — pre-rendered .txt transcripts (fastest).
      2. ``session_rows`` + ``events_dir`` — pre-cached data from
         ``cache_events`` (pipeline path, no HTTP).
      3. ``session_ids`` — fetches from the dashboard API (ad-hoc only).

    Skips sessions whose verdict file already exists in `out_dir` when
    `skip_existing=True`.
    """
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    pairs: list[tuple[str, str]] = []
    if transcript_dir:
        for txt in sorted(Path(transcript_dir).glob("*.txt")):
            pairs.append((txt.stem, txt.read_text(encoding="utf-8")))
    elif session_rows and events_dir:
        ev_dir = Path(events_dir)
        for row in session_rows:
            sid = str(row.get("id", ""))
            ev_file = ev_dir / f"{sid}.json"
            if not ev_file.exists():
                print(f"SKIP {sid}: no cached events at {ev_file}")
                continue
            try:
                raw = json.loads(ev_file.read_text(encoding="utf-8"))
                events = raw.get("events", []) if isinstance(raw, dict) else raw
                meta, tl = extract_from_data(row, events)
                pairs.append((sid, render_transcript(meta, tl)))
            except Exception as e:
                print(f"SKIP {sid}: {e}")
    elif session_ids:
        for sid in session_ids:
            try:
                meta, events = extract_transcript(int(sid))
                pairs.append((str(sid), render_transcript(meta, events)))
            except Exception as e:
                print(f"SKIP {sid}: {e}")
    else:
        raise ValueError("provide transcript_dir, session_rows+events_dir, or session_ids")

    for sid, transcript in pairs:
        if skip_existing and (out_path / f"{sid}.json").exists():
            continue
        yield sid, transcript, build_prompt(transcript)


def write_verdict(session_id: str, agent_reply: str, out_dir: str) -> Path:
    """Parse and persist one verdict. Returns the written path."""
    verdict = parse_verdict(agent_reply)
    out_path = Path(out_dir) / f"{session_id}.json"
    out_path.write_text(json.dumps(verdict, indent=2), encoding="utf-8")
    return out_path
