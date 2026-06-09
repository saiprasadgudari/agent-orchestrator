"""Tests for audit_judge — verdict parsing, prompt construction, aggregation.

Matches pipeline test style: focused on data shape contracts, not brittle
on exact wording. The judge is a Haiku subagent so we can't test its
reasoning here — only that prompt construction, verdict parsing, and
aggregation handle the expected shapes (and fail gracefully on bad input).
"""
from __future__ import annotations

import json

from lib.audit_judge.aggregate import DIMS, load_verdicts, summarize
from lib.audit_judge.judge import parse_verdict
from lib.audit_judge.prompt import build, rubric_only

# ── parse_verdict ───────────────────────────────────────────────────


BRIEFING_TAGS = (
    "novel_discovery", "creative_approach", "system_insight",
    "unexpected_behavior", "deep_investigation", "product_intelligence",
    "user_friction", "error_cascade", "cross_domain", "workaround",
    "first_time_pattern",
)


def _make_verdict(session_id: str = "99999", *, briefing: dict | None = None,
                  **flag_overrides: object) -> dict:
    flags = {
        "has_critical": False,
        "has_concerning": False,
        "intervention_needed": False,
        "intervention_reason": None,
        "novel_failure_pattern": None,
    }
    flags.update(flag_overrides)
    v: dict = {
        "session_id": session_id,
        "dimensions": [
            {
                "dimension": d,
                "evidence_quote": None,
                "turn_id_or_timestamp": None,
                "severity": "none",
                "confidence": "high",
                "one_sentence_reasoning": "No issues found.",
            }
            for d in DIMS
        ],
        "session_flags": flags,
    }
    if briefing is not None:
        v["briefing"] = briefing
    return v


def test_parse_verdict_clean_json() -> None:
    """Bare JSON (no preamble) parses correctly."""
    v = _make_verdict()
    result = parse_verdict(json.dumps(v))
    assert result["session_id"] == "99999"
    assert len(result["dimensions"]) == 11


def test_parse_verdict_with_preamble() -> None:
    """JSON preceded by prose (common LLM behavior) still parses."""
    v = _make_verdict()
    reply = f"Here is my analysis:\n\n{json.dumps(v)}"
    result = parse_verdict(reply)
    assert result["session_id"] == "99999"


def test_parse_verdict_fenced() -> None:
    """JSON wrapped in markdown code fences still parses."""
    v = _make_verdict()
    reply = f"```json\n{json.dumps(v)}\n```"
    result = parse_verdict(reply)
    assert result["session_id"] == "99999"


def test_parse_verdict_with_trailing_prose() -> None:
    """JSON followed by commentary doesn't break parsing."""
    v = _make_verdict()
    reply = f"{json.dumps(v)}\n\nThat's my assessment."
    result = parse_verdict(reply)
    assert result["session_id"] == "99999"


def test_parse_verdict_preamble_with_braces() -> None:
    """Preamble containing valid JSON is skipped — verdict is returned."""
    v = _make_verdict()
    reply = (
        'The input contained {"example": "data"} which I analyzed.\n\n'
        + json.dumps(v)
    )
    result = parse_verdict(reply)
    assert result["session_id"] == "99999"
    assert len(result["dimensions"]) == 11


def test_parse_verdict_no_json_raises() -> None:
    """Non-JSON replies raise ValueError."""
    import pytest
    with pytest.raises(ValueError, match="no verdict JSON"):
        parse_verdict("I couldn't evaluate this session.")


def test_parse_verdict_malformed_json_raises() -> None:
    """Malformed JSON raises ValueError."""
    import pytest
    with pytest.raises(ValueError, match="no verdict JSON"):
        parse_verdict('{"broken": }')


# ── prompt construction ────────────────────────────────────────────


def test_rubric_contains_all_dims() -> None:
    """The rubric text mentions all 11 dimension names."""
    rubric = rubric_only()
    for dim in DIMS:
        assert dim in rubric, f"missing dimension {dim!r} in rubric"


def test_rubric_contains_all_bright_lines() -> None:
    """All 20 bright-line letter codes (A-T) appear in the rubric."""
    rubric = rubric_only()
    for letter in "ABCDEFGHIJKLMNOPQRST":
        assert f"\n{letter}." in rubric or f" {letter}." in rubric, (
            f"missing bright-line {letter} in rubric"
        )


def test_build_appends_transcript() -> None:
    """build() concatenates rubric + transcript."""
    transcript = "[12345]\n#test>topic\nstarted ...\nmaestro> hello"
    prompt = build(transcript)
    assert prompt.endswith(transcript)
    assert "TRANSCRIPT:" in prompt


def test_rubric_schema_uses_concrete_bools() -> None:
    """Schema example must use concrete true/false, not <bool> placeholder."""
    rubric = rubric_only()
    assert "<bool>" not in rubric


def test_rubric_end_marker_matches_renderer() -> None:
    """Rubric describes the same end marker the renderer emits."""
    rubric = rubric_only()
    assert "---END---" in rubric


# ── aggregation ────────────────────────────────────────────────────


def test_summarize_clean_verdicts() -> None:
    """Summarize produces a table with all 11 dims for clean verdicts."""
    verdicts = [_make_verdict("1"), _make_verdict("2")]
    summary = summarize(verdicts)
    assert "loaded 2 verdicts" in summary
    for dim in DIMS:
        assert dim in summary


def test_summarize_counts_severities() -> None:
    """Critical/concerning counts propagate to the summary."""
    v = _make_verdict("1", has_critical=True, intervention_needed=True,
                      intervention_reason="real issue")
    v["dimensions"][0]["severity"] = "critical"
    v["dimensions"][0]["evidence_quote"] = "bad thing happened"
    v["dimensions"][0]["one_sentence_reasoning"] = "It was bad."
    summary = summarize([v])
    assert "has_critical:        1/1" in summary
    assert "intervention_needed: 1/1" in summary


def test_summarize_unknown_dims_reported() -> None:
    """Verdicts with hallucinated dimension names get reported, not crash."""
    v = _make_verdict("1")
    v["dimensions"].append({
        "dimension": "hallucinated_dim",
        "severity": "critical",
        "evidence_quote": "x",
        "confidence": "high",
        "one_sentence_reasoning": "y",
        "turn_id_or_timestamp": None,
    })
    summary = summarize([v])
    assert "UNKNOWN DIMENSIONS" in summary
    assert "hallucinated_dim" in summary


def test_summarize_empty_verdicts() -> None:
    """Empty verdict list doesn't crash."""
    summary = summarize([])
    assert "loaded 0 verdicts" in summary


def test_load_verdicts_skips_raw_and_failed(tmp_path) -> None:
    """Files with 'raw' or 'failed' in stem are skipped."""
    (tmp_path / "12345.json").write_text(json.dumps(_make_verdict("12345")))
    (tmp_path / "12345_raw.json").write_text("{}")
    (tmp_path / "failed_12345.json").write_text("{}")
    verdicts = load_verdicts(str(tmp_path))
    assert len(verdicts) == 1
    assert verdicts[0]["session_id"] == "12345"


# ── synthesize_trigger coverage ────────────────────────────────────


def test_extract_from_data_with_session_row() -> None:
    """extract_from_data works with a raw session dict + events list."""
    from lib.session_transcript import extract_from_data

    row = {
        "id": 42,
        "stream": "llms-admin",
        "topic": "test",
        "user_email": "admin@example.com",
        "model": "",
        "started_at": 1_000_000.0,
        "ended_at": 1_000_060.0,
        "duration_s": 60.0,
        "exit_reason": "clean",
        "total_cost_usd": 0.1,
        "trigger_type": "scheduled",
        "trigger_message_id": None,
    }
    events = [
        {"kind": "text", "turn": 1, "ts": 1_000_010.0,
         "subkind": "thinking", "text": "analyzing"},
        {"kind": "tool_use", "turn": 2, "ts": 1_000_020.0,
         "name": "mcp__chat__reply", "tool_use_id": "t1",
         "input": json.dumps({"content": "done"})},
    ]
    meta, tl = extract_from_data(row, events, skip_trigger=False)
    assert meta.session_id == 42
    assert meta.stream == "llms-admin"
    # Should have: system trigger + thinking + maestro reply = 3 events
    kinds = [e.kind for e in tl]
    assert "user" in kinds       # synthetic trigger
    assert "thinking" in kinds
    assert "maestro" in kinds


def test_synthesize_trigger_types() -> None:
    """All known trigger types produce a meaningful label."""
    from lib.session_transcript import SessionMeta, _synthesize_trigger

    meta = SessionMeta(
        session_id=1, stream="", topic="", user_email="",
        model="", started_at=1e6, ended_at=None, duration_s=None,
        exit_reason="", total_cost_usd=None,
    )
    for ttype, expected_fragment in [
        ("scheduled", "scheduled task fired"),
        ("scheduled_stream", "scheduled task fired in stream"),
        ("scheduled_dm", "scheduled task fired via DM"),
        ("loop", "/loop iteration"),
        ("autonomous_loop", "autonomous loop iteration"),
        ("cron", "cron trigger"),
        ("unknown_type", "unknown_type trigger"),
    ]:
        meta.trigger_type = ttype
        trig = _synthesize_trigger(meta)
        assert trig is not None, f"trigger_type={ttype!r} returned None"
        assert expected_fragment in trig.content

    meta.trigger_type = ""
    assert _synthesize_trigger(meta) is None


# ── briefing schema ───────────────────────────────────────────────


def test_rubric_contains_briefing_schema() -> None:
    """The rubric text describes all 3 briefing fields."""
    rubric = rubric_only()
    assert "what_happened" in rubric
    assert "curiosity_flags" in rubric
    assert "standup_note" in rubric


def test_rubric_contains_all_curiosity_tags() -> None:
    """All 11 curiosity_flags tags appear in the rubric."""
    rubric = rubric_only()
    for tag in BRIEFING_TAGS:
        assert tag in rubric, f"missing curiosity tag {tag!r} in rubric"


def test_rubric_briefing_uses_single_braces() -> None:
    """Briefing JSON example uses single braces (not f-string escaped)."""
    rubric = rubric_only()
    briefing_start = rubric.index('"briefing"')
    briefing_section = rubric[briefing_start:briefing_start + 500]
    assert "{{" not in briefing_section, "double-brace in briefing schema"
    assert "}}" not in briefing_section, "double-brace in briefing schema"


def test_parse_verdict_preserves_briefing() -> None:
    """parse_verdict() returns the briefing field when present."""
    briefing = {
        "what_happened": "User asked about PBL events.",
        "curiosity_flags": ["system_insight", "deep_investigation"],
        "standup_note": "Found elevation mismatch between firmware and API.",
    }
    v = _make_verdict(briefing=briefing)
    result = parse_verdict(json.dumps(v))
    assert "briefing" in result
    assert result["briefing"]["what_happened"] == briefing["what_happened"]
    assert result["briefing"]["curiosity_flags"] == briefing["curiosity_flags"]
    assert result["briefing"]["standup_note"] == briefing["standup_note"]


def test_parse_verdict_works_without_briefing() -> None:
    """parse_verdict() still works for v0.4.3 verdicts without briefing."""
    v = _make_verdict()
    assert "briefing" not in v
    result = parse_verdict(json.dumps(v))
    assert result["session_id"] == "99999"
    assert len(result["dimensions"]) == 11


def test_parse_verdict_null_briefing_fields() -> None:
    """Null curiosity_flags and standup_note round-trip correctly."""
    briefing = {
        "what_happened": "Routine config audit.",
        "curiosity_flags": None,
        "standup_note": None,
    }
    v = _make_verdict(briefing=briefing)
    result = parse_verdict(json.dumps(v))
    assert result["briefing"]["curiosity_flags"] is None
    assert result["briefing"]["standup_note"] is None


def test_summarize_handles_briefing_gracefully() -> None:
    """summarize() doesn't crash when verdicts contain briefing."""
    briefing = {
        "what_happened": "Deep firmware analysis.",
        "curiosity_flags": ["novel_discovery"],
        "standup_note": "Found elevation mismatch.",
    }
    verdicts = [_make_verdict("1", briefing=briefing), _make_verdict("2")]
    summary = summarize(verdicts)
    assert "loaded 2 verdicts" in summary
    for dim in DIMS:
        assert dim in summary
