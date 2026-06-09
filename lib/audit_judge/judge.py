"""Parse a Haiku judge verdict — the response side of the dispatch.

The dispatch itself is the caller's responsibility. The primary path is
a live SessionEnd hook in the session being closed that dispatches ONE
Agent tool call (model="haiku") with the rubric+transcript prompt and
feeds the reply through `parse_verdict()`.

This module's only job is parsing the subagent's JSON reply into a
verdict dict — accept fenced or unfenced JSON, raise on malformed.

A `claude -p` subprocess was the original transport in earlier commits.
It is NOT a supported path: roughly 8x slower and 8x more expensive than
Agent dispatch because each spawn loads the full wrapper. Removed
deliberately. If you need to re-judge a batch of historical sessions,
iterate `lib.audit_judge.run_batch` from a parent session.
"""
from __future__ import annotations

import json


def parse_verdict(agent_reply: str) -> dict:
    """Extract the JSON verdict from a Haiku subagent's reply.

    Scans for the first complete JSON object containing ``"dimensions"``
    (the load-bearing key in the verdict schema). Skips preamble
    fragments that happen to be valid JSON but aren't the verdict.
    Raises ValueError if no matching object is found.
    """
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        idx = agent_reply.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(agent_reply, idx)
            if isinstance(obj, dict) and "dimensions" in obj:
                return obj
            pos = end
        except json.JSONDecodeError:
            pos = idx + 1
    raise ValueError(f"no verdict JSON in agent reply: {agent_reply[:200]}")
