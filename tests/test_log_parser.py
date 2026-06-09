"""Tests for log_parser.py — cost estimation, session_stats, and model pricing.

These are the canonical data shape functions that every dashboard endpoint
and session recording call. Getting pricing wrong silently produces incorrect
cost numbers; getting session_stats wrong causes silent data corruption
when SDK vs accumulated token sources diverge.
"""

from __future__ import annotations

from pathlib import Path

from lib.log_parser import (
    SessionLogState,
    _model_pricing,
    context_limit_for_model,
    estimate_cost,
    parse_log_full,
    session_stats,
)
from tests.conftest import make_assistant_line, make_init_line

# ── _model_pricing ───────────────────────────────────────────────────


def test_model_pricing_exact_match() -> None:
    """Exact model keys match their pricing."""
    p = _model_pricing("claude-opus-4-6")
    assert p["input"] == 5.0
    assert p["output"] == 25.0


def test_model_pricing_substring_match() -> None:
    """Full model IDs with date suffixes still match via substring."""
    p = _model_pricing("claude-opus-4-6-20260301")
    assert p["input"] == 5.0
    p_sonnet = _model_pricing("claude-sonnet-4-6-20260301")
    assert p_sonnet["input"] == 1.0


def test_model_pricing_haiku() -> None:
    """Haiku pricing is cheaper than Sonnet."""
    p = _model_pricing("claude-haiku-4-5-20251001")
    assert p["input"] == 0.25
    assert p["output"] == 1.25


def test_model_pricing_unknown_falls_back() -> None:
    """Unknown models fall back to Opus (most expensive = safe estimate)."""
    p = _model_pricing("some-future-model-5")
    assert p["input"] == 5.0


# ── estimate_cost ────────────────────────────────────────────────────


def test_estimate_cost_opus() -> None:
    """Opus cost calculation with all token types."""
    state = SessionLogState(
        model="claude-opus-4-6",
        input_tokens=100_000,
        output_tokens=10_000,
        cache_read_tokens=50_000,
        cache_creation_tokens=20_000,
    )
    cost = estimate_cost(state)
    # 100k * 5/1M + 20k * 6.25/1M + 50k * 0.50/1M + 10k * 25/1M
    # = 0.50 + 0.125 + 0.025 + 0.25 = 0.90
    assert abs(cost - 0.90) < 0.001


def test_estimate_cost_sonnet() -> None:
    """Sonnet is 5x cheaper than Opus on input/output."""
    state = SessionLogState(
        model="claude-sonnet-4-6",
        input_tokens=100_000,
        output_tokens=10_000,
    )
    cost = estimate_cost(state)
    # 100k * 1/1M + 10k * 5/1M = 0.10 + 0.05 = 0.15
    assert abs(cost - 0.15) < 0.001


def test_estimate_cost_zero_tokens() -> None:
    """Zero tokens → zero cost."""
    state = SessionLogState(model="claude-opus-4-6")
    assert estimate_cost(state) == 0.0


# ── context_limit_for_model ──────────────────────────────────────────


def test_context_limit_1m_models() -> None:
    """Opus 4.8, 4.7, 4.6, and Sonnet 4.6 models have 1M context windows."""
    assert context_limit_for_model("claude-opus-4-8") == 1_000_000
    assert context_limit_for_model("claude-opus-4-7") == 1_000_000
    assert context_limit_for_model("claude-opus-4-6") == 1_000_000
    assert context_limit_for_model("claude-opus-4-6-20260301") == 1_000_000
    assert context_limit_for_model("claude-sonnet-4-6-20260301") == 1_000_000


def test_context_limit_older_models() -> None:
    """Pre-4.6 models have 200K context windows."""
    assert context_limit_for_model("claude-opus-4-5") == 200_000
    assert context_limit_for_model("claude-haiku-4-5") == 200_000
    assert context_limit_for_model("claude-sonnet-3-5") == 200_000


def test_context_limit_unknown() -> None:
    """Unknown models default to 200K (conservative)."""
    assert context_limit_for_model("some-future-model") == 200_000


# ── session_stats ────────────────────────────────────────────────────


def test_session_stats_prefers_sdk_cost() -> None:
    """SDK result_data cost takes precedence over estimate."""
    state = SessionLogState(
        model="claude-opus-4-6",
        input_tokens=100_000,
        output_tokens=10_000,
    )
    state.result_data = {"total_cost_usd": 0.42}
    stats = session_stats(state)
    assert stats["cost_usd"] == 0.42
    assert stats["cost_is_estimate"] is False


def test_session_stats_falls_back_to_estimate() -> None:
    """Without SDK data, cost is estimated from token counts."""
    state = SessionLogState(
        model="claude-opus-4-6",
        input_tokens=100_000,
        output_tokens=10_000,
    )
    stats = session_stats(state)
    assert stats["cost_usd"] is not None
    assert stats["cost_is_estimate"] is True


def test_session_stats_sdk_zero_cost_not_falsy() -> None:
    """SDK cost of 0.0 is a valid value (free-tier), not treated as missing."""
    state = SessionLogState(model="claude-opus-4-6")
    state.result_data = {"total_cost_usd": 0.0}
    stats = session_stats(state)
    assert stats["cost_usd"] == 0.0
    assert stats["cost_is_estimate"] is False


def test_session_stats_prefers_sdk_tokens() -> None:
    """SDK usage tokens take precedence over accumulated counts."""
    state = SessionLogState(
        model="claude-opus-4-6",
        input_tokens=999,  # accumulated (should be overridden)
        output_tokens=999,
    )
    state.result_data = {
        "usage": {"input_tokens": 5000, "output_tokens": 1000},
    }
    stats = session_stats(state)
    assert stats["input_tokens"] == 5000
    assert stats["output_tokens"] == 1000


def test_session_stats_cost_usd_via_fallback_field() -> None:
    """Falls back to 'cost_usd' when 'total_cost_usd' is absent."""
    state = SessionLogState(model="claude-opus-4-6")
    state.result_data = {"cost_usd": 1.23}
    stats = session_stats(state)
    assert stats["cost_usd"] == 1.23
    assert stats["cost_is_estimate"] is False


def test_session_stats_live_includes_context_fields() -> None:
    """is_live=True includes last_turn_context and context_limit."""
    state = SessionLogState(
        model="claude-opus-4-6",
        last_turn_context=50000,
        peak_context=80000,
    )
    stats = session_stats(state, is_live=True)
    assert stats["last_turn_context"] == 50000
    assert stats["context_limit"] == 1_000_000
    assert stats["peak_context"] == 80000


def test_session_stats_not_live_zeros_context() -> None:
    """is_live=False zeros out live-only context fields."""
    state = SessionLogState(
        model="claude-opus-4-6",
        last_turn_context=50000,
        peak_context=80000,
    )
    stats = session_stats(state, is_live=False)
    assert stats["last_turn_context"] == 0
    assert stats["context_limit"] == 0
    assert stats["peak_context"] == 80000  # peak is always present


def test_session_stats_canonical_fields() -> None:
    """session_stats returns all expected fields."""
    state = SessionLogState(model="claude-opus-4-6")
    stats = session_stats(state)
    expected_fields = {
        "turns", "tool_count", "tool_errors", "model",
        "input_tokens", "output_tokens",
        "cache_read_tokens", "cache_creation_tokens",
        "peak_context", "last_turn_context", "context_limit",
        "cost_usd", "cost_is_estimate",
    }
    assert set(stats.keys()) == expected_fields


# ── parse_log_full integration ────────────────────────────────────────


def test_parse_full_empty_file(tmp_path: Path) -> None:
    """Empty log file returns a valid state, not an exception."""
    log = tmp_path / "empty.jsonl"
    log.write_text("")
    state = parse_log_full(str(log))
    assert state.turn_count == 0
    assert state.input_tokens == 0


def test_parse_full_missing_file() -> None:
    """Missing file returns a valid state, not an exception."""
    state = parse_log_full("/nonexistent/session.jsonl")
    assert state.turn_count == 0


def test_parse_full_dedup_split_assistant_lines(tmp_path: Path) -> None:
    """Duplicate assistant message IDs don't double-count tokens."""
    lines = [
        make_init_line(),
        # Same message split across two lines (text + tool_use)
        make_assistant_line(msg_id="msg-001", input_tokens=1000, output_tokens=200),
        make_assistant_line(
            msg_id="msg-001", input_tokens=1000, output_tokens=200,
            tool_use={"name": "Bash", "id": "tu-001"},
        ),
    ]
    log = tmp_path / "dedup.jsonl"
    log.write_text("\n".join(lines) + "\n")

    state = parse_log_full(str(log))
    assert state.input_tokens == 1000  # not 2000
    assert state.output_tokens == 200  # not 400
    assert state.turn_count == 1  # not 2


def test_parse_full_context_tracking(tmp_path: Path) -> None:
    """Peak context tracks the maximum input-side tokens across turns."""
    lines = [
        make_init_line(),
        make_assistant_line(msg_id="m1", input_tokens=5000, cache_read=1000),
        make_assistant_line(msg_id="m2", input_tokens=10000, cache_read=2000),
        make_assistant_line(msg_id="m3", input_tokens=3000),
    ]
    log = tmp_path / "ctx.jsonl"
    log.write_text("\n".join(lines) + "\n")

    state = parse_log_full(str(log))
    assert state.peak_context == 12000  # 10000 + 2000
    assert state.last_turn_context == 3000
