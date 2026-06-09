"""Tests for memory.py knowledge graph: predicate normalization, fact parsing,
supersedure, FTS sanitization, topic writes, and path traversal protection.

Covers the critical data-integrity surface that silently corrupts stored facts
if broken — all pure functions or SQLite-only, no external dependencies.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from lib.memory import (
    CANONICAL_PREDICATES,
    _parse_facts_compact,
    _sanitize_fts_query,
    _sanitize_topic_file,
    _validate_fact_predicates,
    mark_superseded,
    memory_search,
    memory_write,
    memory_write_topic,
    normalize_predicate,
)

# ── normalize_predicate ──────────────────────────────────────────────


def test_normalize_canonical_predicates_map_to_self() -> None:
    """Every canonical predicate normalizes to itself."""
    for p in CANONICAL_PREDICATES:
        assert normalize_predicate(p) == p, f"{p} did not map to itself"


def test_normalize_common_aliases() -> None:
    """Well-known aliases resolve to their canonical form."""
    assert normalize_predicate("uses") == "depends_on"
    assert normalize_predicate("requires") == "depends_on"
    assert normalize_predicate("hosted_on") == "deployed_to"
    assert normalize_predicate("runs_on") == "deployed_to"
    assert normalize_predicate("is") == "is_a"
    assert normalize_predicate("has") == "contains"
    assert normalize_predicate("part_of") == "member_of"
    assert normalize_predicate("leads") == "manages"


def test_normalize_unknown_falls_back_to_relates_to() -> None:
    """Unknown predicates fall back to relates_to, not raising."""
    assert normalize_predicate("xyzzy_unknown") == "relates_to"
    assert normalize_predicate("invented_predicate") == "relates_to"


def test_normalize_empty_returns_empty() -> None:
    """Empty string returns empty string (no fallback)."""
    assert normalize_predicate("") == ""


def test_normalize_case_insensitive() -> None:
    """Normalization is case-insensitive."""
    assert normalize_predicate("USES") == "depends_on"
    assert normalize_predicate("Hosted_On") == "deployed_to"


# ── _validate_fact_predicates ────────────────────────────────────────


def test_validate_normalizes_in_place() -> None:
    """Validation mutates facts to use canonical predicates."""
    facts = [
        {"s": "DataService", "p": "uses", "o": "GPU clusters"},
        {"s": "API", "p": "hosted_on", "o": "GCP"},
    ]
    validated, warnings = _validate_fact_predicates(facts)
    assert validated[0]["p"] == "depends_on"
    assert validated[1]["p"] == "deployed_to"
    assert warnings == []  # known aliases produce no warnings


def test_validate_warns_on_unknown_predicates() -> None:
    """Unknown predicates get warnings and fall back to relates_to."""
    facts = [
        {"s": "A", "p": "totally_made_up", "o": "B"},
        {"s": "C", "p": "another_fake", "o": "D"},
    ]
    validated, warnings = _validate_fact_predicates(facts)
    assert validated[0]["p"] == "relates_to"
    assert validated[1]["p"] == "relates_to"
    assert len(warnings) == 2
    assert "totally_made_up" in warnings[0]


def test_validate_caps_warnings_at_five() -> None:
    """At most 5 warnings are returned."""
    facts = [{"s": f"s{i}", "p": f"fake_{i}", "o": f"o{i}"} for i in range(10)]
    _, warnings = _validate_fact_predicates(facts)
    assert len(warnings) <= 5


# ── _parse_facts_compact ────────────────────────────────────────────


def test_parse_facts_compact_happy() -> None:
    """Valid facts_json produces arrow-formatted strings."""
    facts_json = json.dumps([
        {"s": "DataService", "p": "depends_on", "o": "GPU"},
        {"s": "API", "p": "deployed_to", "o": "GCP"},
    ])
    result = _parse_facts_compact(facts_json)
    assert len(result) == 2
    assert "DataService" in result[0]
    assert "→" in result[0]  # uses arrow char
    assert "GPU" in result[0]


def test_parse_facts_compact_limits_to_three() -> None:
    """Only the first 3 facts are returned."""
    facts = [{"s": f"s{i}", "p": "is_a", "o": f"o{i}"} for i in range(10)]
    result = _parse_facts_compact(json.dumps(facts))
    assert len(result) == 3


def test_parse_facts_compact_empty_returns_empty() -> None:
    """None/empty string returns empty list."""
    assert _parse_facts_compact(None) == []
    assert _parse_facts_compact("") == []


def test_parse_facts_compact_malformed_returns_empty() -> None:
    """Invalid JSON returns empty list, no exception."""
    assert _parse_facts_compact("not json") == []
    assert _parse_facts_compact("{broken") == []


def test_parse_facts_compact_skips_incomplete() -> None:
    """Facts missing s/p/o keys are skipped."""
    facts_json = json.dumps([
        {"s": "A", "p": "is_a"},  # no "o"
        {"s": "B", "p": "is_a", "o": "C"},  # valid
    ])
    result = _parse_facts_compact(facts_json)
    assert len(result) == 1
    assert "B" in result[0]


# ── _sanitize_fts_query ─────────────────────────────────────────────


def test_sanitize_fts_special_chars() -> None:
    """Hyphens, colons, and dots are safely quoted for FTS5."""
    result = _sanitize_fts_query("memory-system config:value version.2")
    # Each token should be double-quoted
    assert '"memory-system"' in result
    assert '"config:value"' in result
    assert '"version.2"' in result


def test_sanitize_fts_empty() -> None:
    """Empty/whitespace query returns empty string."""
    assert _sanitize_fts_query("") == ""
    assert _sanitize_fts_query("   ") == ""


def test_sanitize_fts_strips_internal_quotes() -> None:
    """Double quotes inside tokens are removed to prevent FTS syntax errors."""
    result = _sanitize_fts_query('hello"world')
    assert '""' not in result  # no empty quotes from stripping
    assert "helloworld" in result


# ── _sanitize_topic_file ────────────────────────────────────────────


def test_sanitize_topic_blocks_path_traversal() -> None:
    """Directory separators and .. patterns are stripped."""
    assert "/" not in _sanitize_topic_file("../../etc/passwd")
    assert "\\" not in _sanitize_topic_file("..\\..\\windows\\system32")
    result = _sanitize_topic_file("../../../etc/shadow")
    assert ".." not in result
    assert "etc" in result  # content is preserved, just path sep removed


def test_sanitize_topic_empty_becomes_untitled() -> None:
    """Empty/dots-only input returns 'untitled'."""
    assert _sanitize_topic_file("") == "untitled"
    assert _sanitize_topic_file("...") == "untitled"
    assert _sanitize_topic_file("..") == "untitled"


def test_sanitize_topic_length_limit() -> None:
    """Names are truncated to 251 chars (leaving room for .md)."""
    long_name = "a" * 300
    assert len(_sanitize_topic_file(long_name)) == 251


# ── mark_superseded (SQLite integration) ─────────────────────────────


def test_mark_superseded_sets_stale(mem_dir: Path) -> None:
    """Superseding an entry sets stale=1 and valid_until."""
    memory_write(mem_dir, "old fact about weather", ["weather"])
    # Get the entry id
    db = sqlite3.connect(str(mem_dir / "memory_index.db"))
    entry_id = db.execute("SELECT id FROM memory_entries LIMIT 1").fetchone()[0]
    db.close()

    result = mark_superseded(mem_dir, entry_id, reason="outdated")
    assert "Marked entry" in result
    assert "superseded" in result

    # Verify DB state
    db = sqlite3.connect(str(mem_dir / "memory_index.db"))
    row = db.execute(
        "SELECT stale, valid_until FROM memory_entries WHERE id = ?", (entry_id,)
    ).fetchone()
    db.close()
    assert row[0] == 1  # stale
    assert row[1] is not None  # valid_until set


def test_mark_superseded_nonexistent(mem_dir: Path) -> None:
    """Superseding a nonexistent entry returns an error."""
    # Ensure DB exists
    memory_write(mem_dir, "setup", ["test"])
    result = mark_superseded(mem_dir, 99999)
    assert "not found" in result


def test_mark_superseded_idempotent(mem_dir: Path) -> None:
    """Double-superseding returns 'already superseded'."""
    memory_write(mem_dir, "will be superseded", ["test"])
    db = sqlite3.connect(str(mem_dir / "memory_index.db"))
    entry_id = db.execute("SELECT id FROM memory_entries LIMIT 1").fetchone()[0]
    db.close()

    mark_superseded(mem_dir, entry_id)
    result = mark_superseded(mem_dir, entry_id)
    assert "already" in result.lower()


# ── memory_write with facts and validation ────────────────────────────


def test_write_with_structured_facts(mem_dir: Path) -> None:
    """Agent-provided facts are stored in memory_facts table."""
    facts = [{"s": "DataService", "p": "uses", "o": "GPU"}]
    memory_write(mem_dir, "DataService runs on GPUs", ["infra"], facts=facts)

    db = sqlite3.connect(str(mem_dir / "memory_index.db"))
    row = db.execute(
        "SELECT subject, predicate, object FROM memory_facts LIMIT 1"
    ).fetchone()
    db.close()
    assert row is not None
    assert row[1] == "depends_on"  # normalized from "uses"


def test_write_invalid_category_warning(mem_dir: Path) -> None:
    """Invalid category produces a warning and isn't stored."""
    result = memory_write(mem_dir, "test", ["tag"], category="invalid_cat")
    assert "Invalid category" in result

    db = sqlite3.connect(str(mem_dir / "memory_index.db"))
    row = db.execute("SELECT category FROM memory_entries LIMIT 1").fetchone()
    db.close()
    assert row[0] == ""  # not stored


def test_write_invalid_importance_warning(mem_dir: Path) -> None:
    """Importance outside 1-5 produces a warning and resets to 0."""
    result = memory_write(mem_dir, "test", ["tag"], importance=10)
    assert "Invalid importance" in result

    db = sqlite3.connect(str(mem_dir / "memory_index.db"))
    row = db.execute("SELECT importance FROM memory_entries LIMIT 1").fetchone()
    db.close()
    assert row[0] == 0


# ── memory_write_topic ────────────────────────────────────────────────


def test_write_topic_uses_sanitized_source(mem_dir: Path) -> None:
    """Topic writes use source='topic/{sanitized_name}'."""
    memory_write_topic(mem_dir, "scheduler notes", ["ops"], topic_file="my-topic")

    db = sqlite3.connect(str(mem_dir / "memory_index.db"))
    row = db.execute("SELECT source FROM memory_entries LIMIT 1").fetchone()
    db.close()
    assert row[0] == "topic/my-topic"


def test_write_topic_blocks_traversal(mem_dir: Path) -> None:
    """Path traversal in topic_file is sanitized."""
    memory_write_topic(mem_dir, "test", ["tag"], topic_file="../../etc/shadow")

    db = sqlite3.connect(str(mem_dir / "memory_index.db"))
    row = db.execute("SELECT source FROM memory_entries LIMIT 1").fetchone()
    db.close()
    assert "/" not in row[0].replace("topic/", "", 1)  # no extra slashes
    assert ".." not in row[0]


# ── Search modes (facts/entity) ──────────────────────────────────────


def test_search_facts_mode(mem_dir: Path) -> None:
    """mode='facts' queries the knowledge graph."""
    facts = [{"s": "Maestro", "p": "is_a", "o": "AI assistant"}]
    memory_write(mem_dir, "Maestro is our AI assistant", ["agent"], facts=facts)

    result = memory_search(mem_dir, "Maestro", mode="facts")
    assert "Maestro" in result
    assert "is_a" in result
    assert "AI assistant" in result


def test_search_entity_mode(mem_dir: Path) -> None:
    """mode='entity' finds entries mentioning a named entity."""
    memory_write(
        mem_dir, "Admin works on the listener", ["eng"],
        entities=["Admin"], facts=[{"s": "Admin", "p": "works_on", "o": "listener"}],
    )

    result = memory_search(mem_dir, "Admin", mode="entity")
    assert "Admin" in result
    assert "listener" in result


def test_search_facts_mode_no_results(mem_dir: Path) -> None:
    """mode='facts' returns appropriate message when no facts match."""
    memory_write(mem_dir, "unrelated note", ["misc"])
    result = memory_search(mem_dir, "nonexistent_entity_xyz", mode="facts")
    assert "No knowledge graph matches" in result
