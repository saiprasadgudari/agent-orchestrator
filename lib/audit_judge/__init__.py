"""Per-session LLM-judge harness for reviewing agent sessions.

The judge is a fresh-context Haiku-4.5 subagent dispatched via the Agent
tool from a running session. Dispatch is intentionally external to this
package: this package owns prompt construction, verdict parsing, and
persistence helpers, while the caller (a live SessionEnd hook, a manual
audit command, etc.) owns the Agent tool calls themselves.

LIVE PER-SESSION JUDGE (NOT YET WIRED):

    The session being closed, before its `end_session("")` call:
      1. Build session_row + events from its own state
      2. Extract → extract_from_data(session_row, events)
      3. Build prompt → build_prompt(render(meta, timeline))
      4. Dispatch ONE Agent tool call: model="haiku", prompt=above
      5. Parse the reply → parse_verdict(agent_reply)
      6. Persist verdict (DB integration pending — currently file-only
         via run_batch.write_verdict)
      7. end_session("")

    One Agent call per session. A native primitive that inherits auth
    from the parent. Roughly 12s wall-clock per call.

    Subagents do NOT have Agent tool access (the harness is intentionally
    non-recursive), so a batch backfill cannot fan out via nested Agent
    dispatch. For ad-hoc historical re-judging when the rubric changes,
    iterate `iter_jobs(...)` from a parent session and dispatch Agent
    calls directly (one tool_use block per session, parallelized where
    context allows).

    A `claude -p` subprocess is NOT a supported path. It works because
    nested sessions inherit auth via the environment, but it is roughly
    8x slower and 8x more expensive due to wrapper overhead per spawn.
    Avoid it. If pure Agent dispatch isn't viable for a backfill use
    case, that is a signal to limit the scope of the backfill, not to
    add subprocess machinery.

Public API:

    prompt.build(transcript)        # rubric + transcript → Agent-ready prompt
    prompt.rubric_only()            # rubric without a transcript
    judge.parse_verdict(reply)      # parse JSON verdict from Agent reply
    run_batch.iter_jobs(...)        # yields (sid, transcript, prompt) tuples
    run_batch.write_verdict(...)    # parse + persist verdict to JSON file
    aggregate.summarize(verdicts)   # printable per-dim distribution
    aggregate.load_verdicts(path)   # load verdict JSONs from a directory

``iter_jobs`` input modes (priority order):
    1. ``transcript_dir`` — pre-rendered .txt files (fastest)
    2. ``session_rows`` + ``events_dir`` — cache_events output (no HTTP)
    3. ``session_ids`` — fetches from the dashboard API (ad-hoc only)

Rubric: ``lib/audit_judge/prompt.py`` (v0.6.0) — the ``_RUBRIC`` string is the single source of truth.
"""
from lib.audit_judge.judge import parse_verdict  # noqa: F401
from lib.audit_judge.prompt import build as build_prompt  # noqa: F401
