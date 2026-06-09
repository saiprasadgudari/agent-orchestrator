"""Tests for memory dreaming/consolidation tools.

Validates stats, scan, find_duplicates, find_contradictions,
bulk_supersede, merge, and update_entry.
"""

from __future__ import annotations

from pathlib import Path

from lib.memory import (
    _ensure_facts_table,
    _get_db_conn,
    mark_superseded,
    memory_bulk_supersede,
    memory_find_contradictions,
    memory_merge,
    memory_scan,
    memory_stats,
    memory_update_entry,
    memory_write,
)


def _seed_entries(mem_dir: Path, count: int = 5) -> list[int]:
    """Write N entries and return their IDs."""
    ids = []
    for i in range(count):
        result = memory_write(
            mem_dir,
            f"Test entry number {i} about topic-{i % 3}",
            [f"tag{i}"],
            stream=f"stream-{i % 2}",
            topic=f"topic-{i % 3}",
            importance=max(1, (i % 5) + 1),
            category="episode" if i % 2 == 0 else "fact",
            facts=[{"s": f"thing-{i}", "p": "status", "o": f"value-{i}"}],
            entities=[f"entity-{i}"],
        )
        eid = int(result.split("#")[1].split(")")[0])
        ids.append(eid)
    return ids


# ── memory_stats ──────────────────────────────────────────────────


def test_stats_empty(mem_dir: Path) -> None:
    stats = memory_stats(mem_dir)
    assert stats["total"] == 0
    assert stats["stale_total"] == 0
    assert stats["zero_use_count"] == 0


def test_stats_with_entries(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 5)
    stats = memory_stats(mem_dir)
    assert stats["total"] == 5
    assert stats["stale_total"] == 0
    assert sum(stats["age_histogram"].values()) == 5
    assert "episode" in stats["by_category"] or "fact" in stats["by_category"]


def test_stats_after_supersede(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 3)
    mark_superseded(mem_dir, ids[0])
    stats = memory_stats(mem_dir)
    assert stats["total"] == 2
    assert stats["stale_total"] == 1


# ── memory_scan ───────────────────────────────────────────────────


def test_scan_all(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 5)
    entries = memory_scan(mem_dir)
    assert len(entries) == 5


def test_scan_by_category(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 6)
    episodes = memory_scan(mem_dir, category="episode")
    facts = memory_scan(mem_dir, category="fact")
    assert all(e["category"] == "episode" for e in episodes)
    assert all(e["category"] == "fact" for e in facts)
    assert len(episodes) + len(facts) == 6


def test_scan_by_importance(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 5)
    low = memory_scan(mem_dir, importance_max=2)
    assert all(e["importance"] <= 2 for e in low)


def test_scan_by_use_count(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 3)
    unused = memory_scan(mem_dir, use_count_max=0)
    assert len(unused) == 3
    assert all(e["use_count"] == 0 for e in unused)


def test_scan_by_stream(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 4)
    s0 = memory_scan(mem_dir, stream="stream-0")
    assert all(e["stream"] == "stream-0" for e in s0)


def test_scan_pagination(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 10)
    page1 = memory_scan(mem_dir, limit=3, offset=0)
    page2 = memory_scan(mem_dir, limit=3, offset=3)
    assert len(page1) == 3
    assert len(page2) == 3
    ids1 = {e["id"] for e in page1}
    ids2 = {e["id"] for e in page2}
    assert ids1.isdisjoint(ids2)


def test_scan_sort(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 5)
    asc = memory_scan(mem_dir, sort="importance_asc")
    desc = memory_scan(mem_dir, sort="importance_desc")
    assert asc[0]["importance"] <= asc[-1]["importance"]
    assert desc[0]["importance"] >= desc[-1]["importance"]


# ── memory_find_contradictions ────────────────────────────────────


def test_find_contradictions_none(mem_dir: Path) -> None:
    _seed_entries(mem_dir, 3)
    contradictions = memory_find_contradictions(mem_dir)
    assert len(contradictions) == 0


def test_find_contradictions_detected(mem_dir: Path) -> None:
    memory_write(
        mem_dir, "DataService runs on fly.io", ["infra"],
        facts=[{"s": "DataService", "p": "deployed_to", "o": "fly.io"}],
        importance=3, category="fact",
    )
    memory_write(
        mem_dir, "DataService runs on AWS", ["infra"],
        facts=[{"s": "DataService", "p": "deployed_to", "o": "AWS"}],
        importance=3, category="fact",
    )
    contradictions = memory_find_contradictions(mem_dir)
    assert len(contradictions) >= 1
    c = contradictions[0]
    assert c["subject"] == "DataService"
    assert c["predicate"] == "deployed_to"
    objects = {v["object"] for v in c["values"]}
    assert "fly.io" in objects
    assert "AWS" in objects


# ── memory_bulk_supersede ─────────────────────────────────────────


def test_bulk_supersede(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 5)
    result = memory_bulk_supersede(mem_dir, ids[:3], reason="test cleanup")
    assert "Superseded 3/3" in result

    stats = memory_stats(mem_dir)
    assert stats["total"] == 2
    assert stats["stale_total"] == 3


def test_bulk_supersede_empty(mem_dir: Path) -> None:
    result = memory_bulk_supersede(mem_dir, [])
    assert "No entries" in result


def test_bulk_supersede_invalidates_facts(mem_dir: Path) -> None:
    memory_write(
        mem_dir, "Kai prefers Python", ["pref"],
        facts=[{"s": "Kai", "p": "prefers", "o": "Python"}],
        importance=3, category="fact",
    )
    conn = _get_db_conn(Path(mem_dir))
    try:
        _ensure_facts_table(conn)
        active = conn.execute(
            "SELECT COUNT(*) FROM memory_facts WHERE valid_until IS NULL"
        ).fetchone()[0]
        assert active >= 1
    finally:
        conn.close()

    # Get the entry ID
    entries = memory_scan(mem_dir)
    eid = entries[0]["id"]

    memory_bulk_supersede(mem_dir, [eid])

    conn = _get_db_conn(Path(mem_dir))
    try:
        active = conn.execute(
            "SELECT COUNT(*) FROM memory_facts "
            "WHERE entry_id = ? AND valid_until IS NULL",
            (eid,),
        ).fetchone()[0]
        assert active == 0
    finally:
        conn.close()


# ── memory_merge ──────────────────────────────────────────────────


def test_merge_basic(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 3)
    result = memory_merge(
        mem_dir, ids,
        "Consolidated summary of 3 entries",
        facts=[{"s": "summary", "p": "covers", "o": "3 entries"}],
        importance=3,
        category="episode",
    )
    assert "Merged 3 entries into #" in result

    stats = memory_stats(mem_dir)
    assert stats["total"] == 1
    assert stats["stale_total"] == 3


def test_merge_preserves_source_ids(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 2)
    memory_merge(
        mem_dir, ids,
        "Merged content",
        importance=3,
        category="episode",
    )

    conn = _get_db_conn(Path(mem_dir))
    try:
        row = conn.execute(
            "SELECT tags FROM memory_entries WHERE source = 'consolidation'"
        ).fetchone()
        assert row is not None
        for eid in ids:
            assert str(eid) in row[0]
    finally:
        conn.close()


def test_merge_empty_text_rejected(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 2)
    result = memory_merge(mem_dir, ids, "   ")
    assert "Error" in result


# ── memory_update_entry ───────────────────────────────────────────


def test_update_importance(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 1)
    result = memory_update_entry(mem_dir, ids[0], importance=5)
    assert "importance" in result

    entries = memory_scan(mem_dir, importance_min=5)
    assert len(entries) == 1
    assert entries[0]["id"] == ids[0]


def test_update_category(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 1)
    result = memory_update_entry(mem_dir, ids[0], category="procedure")
    assert "category" in result

    entries = memory_scan(mem_dir, category="procedure")
    assert len(entries) == 1


def test_update_facts(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 1)
    new_facts = [{"s": "X", "p": "is_a", "o": "Y"}]
    result = memory_update_entry(mem_dir, ids[0], facts=new_facts)
    assert "facts" in result

    conn = _get_db_conn(Path(mem_dir))
    try:
        _ensure_facts_table(conn)
        row = conn.execute(
            "SELECT COUNT(*) FROM memory_facts WHERE entry_id = ? AND subject = 'X'",
            (ids[0],),
        ).fetchone()
        assert row[0] == 1
    finally:
        conn.close()


def test_update_invalid_importance_rejected(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 1)
    result = memory_update_entry(mem_dir, ids[0], importance=10)
    assert "Error" in result


def test_update_invalid_category_rejected(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 1)
    result = memory_update_entry(mem_dir, ids[0], category="invalid_cat")
    assert "Error" in result


def test_update_nonexistent_entry(mem_dir: Path) -> None:
    result = memory_update_entry(mem_dir, 99999, importance=3)
    assert "not found" in result


def test_update_superseded_entry_rejected(mem_dir: Path) -> None:
    ids = _seed_entries(mem_dir, 1)
    mark_superseded(mem_dir, ids[0])
    result = memory_update_entry(mem_dir, ids[0], importance=5)
    assert "superseded" in result


# ── facts table sync ──────────────────────────────────────────────


def test_write_syncs_to_facts_table(mem_dir: Path) -> None:
    memory_write(
        mem_dir, "Test fact sync", ["test"],
        facts=[{"s": "A", "p": "depends_on", "o": "B"}],
        importance=3, category="fact",
    )

    conn = _get_db_conn(Path(mem_dir))
    try:
        _ensure_facts_table(conn)
        row = conn.execute(
            "SELECT subject, predicate, object FROM memory_facts "
            "WHERE subject = 'A' AND predicate = 'depends_on'"
        ).fetchone()
        assert row is not None
        assert row[2] == "B"
    finally:
        conn.close()
