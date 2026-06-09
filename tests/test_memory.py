"""Tests for lib.memory — persistent memory system.

Validates write/search lifecycle, permanent vs daily storage,
security wrapping, and edge cases.
"""

from __future__ import annotations

from pathlib import Path

from lib.memory import (
    memory_search,
    memory_write,
)

# mem_dir fixture provided by conftest.py


# ── Write Tests ─────────────────────────────────────────────────────────


def test_write_daily(mem_dir: Path) -> None:
    """Memory write inserts into DB and returns confirmation."""
    result = memory_write(mem_dir, "test content", ["tag1"], stream="eng", topic="test")
    assert "Memory saved (entry #" in result


def test_write_permanent(mem_dir: Path) -> None:
    """Permanent flag is deprecated but still accepted; writes to DB."""
    result = memory_write(mem_dir, "permanent fact", ["important"], permanent=True)
    assert "Memory saved (entry #" in result


def test_write_includes_stream_topic(mem_dir: Path) -> None:
    """Written entries store stream and topic in the DB."""
    import sqlite3
    memory_write(mem_dir, "some note", ["ops"], stream="engineering", topic="deploys")

    db_path = mem_dir / "memory_index.db"
    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT stream, topic FROM memory_entries ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert row[0] == "engineering"
    assert row[1] == "deploys"


def test_write_multiple_tags(mem_dir: Path) -> None:
    """Multiple tags are stored in the DB entry."""
    import sqlite3
    memory_write(mem_dir, "multi-tag note", ["alpha", "beta", "gamma"], permanent=True)

    db_path = mem_dir / "memory_index.db"
    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT tags FROM memory_entries ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert "#alpha" in row[0]
    assert "#beta" in row[0]
    assert "#gamma" in row[0]


def test_write_empty_tags(mem_dir: Path) -> None:
    """Empty tag list stores empty tags string."""
    import sqlite3
    memory_write(mem_dir, "no tags", [], permanent=True)

    db_path = mem_dir / "memory_index.db"
    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT tags, block_text FROM memory_entries ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()
    assert row[0] == ""
    assert "no tags" in row[1]


def test_write_appends(mem_dir: Path) -> None:
    """Successive writes create separate DB entries."""
    import sqlite3
    memory_write(mem_dir, "first", ["a"], permanent=True)
    memory_write(mem_dir, "second", ["b"], permanent=True)

    db_path = mem_dir / "memory_index.db"
    conn = sqlite3.connect(str(db_path))
    rows = conn.execute(
        "SELECT block_text FROM memory_entries ORDER BY id"
    ).fetchall()
    conn.close()
    texts = [r[0] for r in rows]
    assert "first" in texts
    assert "second" in texts


# ── Search Tests ────────────────────────────────────────────────────────


def test_search_finds_permanent(mem_dir: Path) -> None:
    """Search returns matches from MEMORY.md."""
    memory_write(mem_dir, "balloon W-123 launched", ["launch"], permanent=True)

    result = memory_search(mem_dir, "balloon")
    assert "1 memory match" in result
    assert "balloon W-123" in result


def test_search_finds_daily(mem_dir: Path) -> None:
    """Search returns matches from daily logs."""
    memory_write(mem_dir, "daily note about deploy", ["unrelated_tag"])

    result = memory_search(mem_dir, "deploy")
    assert "memory match" in result
    assert "deploy" in result


def test_search_case_insensitive(mem_dir: Path) -> None:
    """Search is case-insensitive."""
    memory_write(mem_dir, "Kubernetes cluster updated", ["k8s"], permanent=True)

    result = memory_search(mem_dir, "kubernetes")
    assert "1 memory match" in result

    result_upper = memory_search(mem_dir, "KUBERNETES")
    assert "1 memory match" in result_upper


def test_search_no_results(mem_dir: Path) -> None:
    """Search returns appropriate message when nothing matches."""
    memory_write(mem_dir, "unrelated note", ["misc"], permanent=True)

    result = memory_search(mem_dir, "xyznonexistent")
    assert result == "No memory matches found for: xyznonexistent"


def test_search_empty_directory(mem_dir: Path) -> None:
    """Search on an empty data directory returns no results."""
    result = memory_search(mem_dir, "anything")
    assert "No memory matches found" in result


def test_search_respects_limit(mem_dir: Path) -> None:
    """Search respects the limit parameter."""
    for i in range(10):
        memory_write(mem_dir, f"match-item-{i}", ["item"], permanent=True)

    result = memory_search(mem_dir, "match-item", limit=3)
    assert "3 memory match" in result


def test_search_wraps_in_security_markers(mem_dir: Path) -> None:
    """Search results are wrapped in EXTERNAL_UNTRUSTED_CONTENT markers."""
    memory_write(mem_dir, "sensitive data here", ["sec"], permanent=True)

    result = memory_search(mem_dir, "sensitive")
    assert "<<<EXTERNAL_UNTRUSTED_CONTENT" in result
    assert "<<<END_EXTERNAL_UNTRUSTED_CONTENT>>>" in result
    assert "SECURITY:" in result

