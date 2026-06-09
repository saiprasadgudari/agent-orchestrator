"""Memory system.

All writes go to the ``memory_entries`` SQLite table (DB-only, no markdown).
FTS5 index is rebuilt from ``memory_entries`` and incrementally updated on writes.
``memory_vec`` virtual table (sqlite-vec) provides embedding-based retrieval.
Hybrid search: FTS5 + vector similarity merged via Reciprocal Rank Fusion.

Legacy markdown files (MEMORY.md, daily/*.md, topics/*.md) are still read
by ``_backfill_entries()`` on first access to populate the DB from old data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from lib.security import wrap_external_content as _wrap_external_content

logger = logging.getLogger(__name__)

# Whether sqlite-vec is available (set on first _ensure_entries_table call)
_sqlite_vec_available: bool | None = None

# ── FTS5 Index ──────────────────────────────────────────────────────


def _get_fts_db(base_path: Path) -> Path:
    """Return path to the FTS index DB."""
    return base_path / "memory_index.db"


def _ensure_fts_index(base_path: Path) -> None:
    """Create or rebuild FTS5 index from ``memory_entries`` table.

    Called once on first search if the index DB doesn't exist.
    After that, writes use _index_block() for O(1) incremental inserts.

    Both FTS and entries live in the same DB (``memory_index.db``),
    so we can INSERT ... SELECT directly.
    """
    db_path = _get_fts_db(base_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        _ensure_entries_table(conn)
        # Single transaction so concurrent readers see either the old or new index,
        # never an absent table.
        with conn:
            conn.execute("DROP TABLE IF EXISTS memory_fts")
            conn.execute(
                "CREATE VIRTUAL TABLE memory_fts "
                "USING fts5(source, block_text, block_hash UNINDEXED)"
            )
            conn.execute(
                """INSERT INTO memory_fts (source, block_text, block_hash)
                   SELECT source, block_text, block_hash
                   FROM memory_entries
                   WHERE stale = 0"""
            )
    finally:
        conn.close()


def _index_block(base_path: Path, source_name: str, block_text: str) -> None:
    """Insert new content into the FTS index (incremental update).

    Inserts the whole block_text as a single FTS row (matching the
    granularity of ``memory_entries.block_text``).

    If the index DB doesn't exist yet, falls back to a full rebuild.
    """
    db_path = _get_fts_db(base_path)
    if not db_path.exists():
        _ensure_fts_index(base_path)
        return
    stripped = block_text.strip()
    if not stripped:
        return
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        # Detect old FTS schema missing block_hash column and rebuild
        try:
            conn.execute("SELECT block_hash FROM memory_fts LIMIT 0")
        except sqlite3.OperationalError:
            conn.close()
            _ensure_fts_index(base_path)
            return
        conn.execute(
            "INSERT INTO memory_fts (source, block_text, block_hash) VALUES (?, ?, ?)",
            (source_name, stripped, _block_hash(stripped)),
        )
        conn.commit()
    finally:
        conn.close()


def _sanitize_fts_query(query: str) -> str:
    """Quote FTS5 query tokens to prevent syntax errors.

    FTS5 treats hyphens as NOT, colons as column filters, etc.
    Quoting each token makes them literal matches.
    Returns empty string if no valid tokens (caller should handle).
    """
    tokens = query.split()
    # Quote each token to make special chars (-, :, .) literal
    # Also escape internal double quotes
    quoted = [f'"{t.replace(chr(34), "")}"' for t in tokens if t.strip()]
    return " ".join(quoted) if quoted else ""


def _memory_search_fts(base_path: Path, query: str, limit: int = 5) -> list[tuple[str, str]]:
    """Search memory via FTS5. Returns [(source, block_text), ...]."""
    db_path = _get_fts_db(base_path)
    if not db_path.exists():
        _ensure_fts_index(base_path)

    safe_query = _sanitize_fts_query(query)
    if not safe_query:
        return []
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        rows = conn.execute(
            "SELECT source, block_text FROM memory_fts "
            "WHERE memory_fts MATCH ? ORDER BY rank LIMIT ?",
            (safe_query, limit),
        ).fetchall()
    finally:
        conn.close()
    return rows


# ── Structured entries table ────────────────────────────────────────


def _get_db_conn(base_path: Path) -> sqlite3.Connection:
    """Return a connection to the shared memory DB (same as FTS)."""
    db_path = _get_fts_db(base_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_entries_table(conn: sqlite3.Connection) -> None:
    """Create the memory_entries table and sqlite-vec virtual table if needed."""
    global _sqlite_vec_available

    conn.execute("""
        CREATE TABLE IF NOT EXISTS memory_entries (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            source      TEXT NOT NULL,
            block_text  TEXT NOT NULL,
            block_hash  TEXT NOT NULL UNIQUE,
            tags        TEXT DEFAULT '',
            stream      TEXT DEFAULT '',
            topic       TEXT DEFAULT '',
            user_email  TEXT DEFAULT '',
            created_at  REAL NOT NULL,
            last_used   REAL,
            use_count   INTEGER DEFAULT 0,
            stale       INTEGER DEFAULT 0,
            valid_from  REAL,
            valid_until REAL,
            facts_json  TEXT DEFAULT '',
            embedding   BLOB,
            importance  INTEGER DEFAULT 0,
            category    TEXT DEFAULT '',
            entities    TEXT DEFAULT ''
        )
    """)
    # Migration: add columns if they don't exist (pre-existing DBs)
    for col, typ, default in [
        ("importance", "INTEGER", "0"),
        ("category", "TEXT", "''"),
        ("entities", "TEXT", "''"),
    ]:
        try:
            conn.execute(f"ALTER TABLE memory_entries ADD COLUMN {col} {typ} DEFAULT {default}")
        except sqlite3.OperationalError:
            pass  # column already exists
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_entries_user "
        "ON memory_entries(user_email)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_entries_created "
        "ON memory_entries(created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_entries_stream "
        "ON memory_entries(stream)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_entries_stale_valid "
        "ON memory_entries(stale, valid_until)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_entries_category "
        "ON memory_entries(category)"
    )
    conn.commit()

    # One-time entity delimiter migration (space → pipe)
    try:
        migrated = conn.execute(
            """UPDATE memory_entries
               SET entities = REPLACE(entities, ' ', '|')
               WHERE entities != '' AND entities NOT LIKE '%|%'"""
        ).rowcount
        if migrated:
            conn.commit()
            logger.info("Migrated %d entity entries from space to pipe delimiter", migrated)
    except Exception:
        pass

    # Try to load sqlite-vec for vector search
    if _sqlite_vec_available is None:
        try:
            import sqlite_vec
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory_vec "
                "USING vec0(id INTEGER PRIMARY KEY, embedding float[3072])"
            )
            conn.commit()
            _sqlite_vec_available = True
            logger.debug("sqlite-vec loaded successfully")
        except Exception:
            _sqlite_vec_available = False
            logger.debug("sqlite-vec not available, vector search disabled", exc_info=True)
    elif _sqlite_vec_available:
        try:
            import sqlite_vec
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
        except Exception:
            _sqlite_vec_available = False


def _load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """Load sqlite-vec extension into an existing connection. Returns success."""
    if not _sqlite_vec_available:
        return False
    try:
        import sqlite_vec
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        return True
    except Exception:
        return False


def _block_hash(text: str) -> str:
    """SHA-256 hash of block text for deduplication."""
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _extract_facts(text: str) -> list[dict]:
    """Lightweight heuristic fact extraction from text.

    Extracts simple subject-predicate-object triples from common patterns.
    """
    facts = []
    patterns = [
        (r"(\w[\w\s]*?)'s\s+email\s+is\s+(\S+)", "email"),
        (r"(\w[\w\s]*?)\s+uses?\s+(\w[\w\s]*?)(?:\.|$|\n)", "uses"),
        (r"(\w[\w\s]*?)\s+requires?\s+(\w[\w\s]*?)(?:\.|$|\n)", "requires"),
        (r"(\w[\w\s]*?)\s+prefers?\s+(\w[\w\s]*?)(?:\.|$|\n)", "prefers"),
        (r"(\w[\w\s]*?)\s+is\s+(?:a|an|the)\s+(\w[\w\s]*?)(?:\.|$|\n)", "is_a"),
        (r"(\w[\w\s]*?)\s+works?\s+(?:on|at|in)\s+(\w[\w\s]*?)(?:\.|$|\n)", "works_on"),
    ]
    for pattern, predicate in patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            subj = match.group(1).strip()
            obj = match.group(2).strip()
            if len(subj) < 50 and len(obj) < 100:
                facts.append({"s": subj, "p": predicate, "o": obj})
    return facts


# ── Taxonomy Constants (single source of truth) ──────────────────

VALID_CATEGORIES = frozenset({
    "fact", "episode", "preference", "procedure", "reference",
    "person", "organization", "concept", "goal", "location",
})

CANONICAL_PREDICATES = frozenset({
    "is_a", "contains", "depends_on", "deployed_to", "configured_with",
    "located_at", "created", "owns", "works_on", "requested",
    "blocked_by", "caused_by", "modifies", "fixes", "covers",
    "prefers", "status", "scheduled", "posted_to", "sourced_from",
    "last_checked", "metric",
    "knows", "member_of", "interested_in", "manages",
    "started_on", "ended_on", "relates_to",
})

PREDICATE_ALIASES: dict[str, str] = {
    "is_a": "is_a", "is": "is_a", "was": "is_a", "type": "is_a",
    "depends_on": "depends_on", "uses": "depends_on", "requires": "depends_on",
    "needs": "depends_on", "used_for": "depends_on", "used": "depends_on",
    "configured_with": "configured_with", "has_config": "configured_with",
    "set_to": "configured_with", "config": "configured_with",
    "located_at": "located_at", "located_in": "located_at",
    "defined_in": "located_at", "found_in": "located_at", "accessible_at": "located_at",
    "deployed_to": "deployed_to", "runs_on": "deployed_to",
    "hosted_on": "deployed_to", "runs": "deployed_to",
    "contains": "contains", "includes": "contains", "has": "contains", "provides": "contains",
    "created": "created", "created_by": "created", "created_for": "created", "authored_by": "created",
    "owns": "owns", "owned_by": "owns", "assigned_to": "owns", "belongs_to": "owns",
    "works_on": "works_on", "involves": "works_on",
    "requested": "requested", "requested_by": "requested",
    "asked_about": "requested", "reported": "requested",
    "status": "status", "result": "status", "confirmed": "status",
    "completed": "status", "approved": "status", "merged": "status",
    "blocked_by": "blocked_by", "has_issue": "blocked_by",
    "lacks": "blocked_by", "missing": "blocked_by", "has_no": "blocked_by", "has_todo": "blocked_by",
    "caused_by": "caused_by", "causes": "caused_by", "caused": "caused_by", "affects": "caused_by",
    "modifies": "modifies", "adds": "modifies", "removes": "modifies", "implements": "modifies",
    "fixes": "fixes",
    "covers": "covers", "targets": "covers", "supports": "covers", "handles": "covers",
    "prefers": "prefers",
    "scheduled": "scheduled", "scheduled_at": "scheduled",
    "scheduled_for": "scheduled", "occurred_at": "scheduled",
    "posted_to": "posted_to", "posted_in": "posted_to",
    "posted_on": "posted_to", "uploaded_to": "posted_to",
    "metric": "metric", "count": "metric", "total_count": "metric",
    "mission_count": "metric", "current_max": "metric",
    "last_checked": "last_checked", "last_checked_at": "last_checked",
    "last_notified": "last_checked", "last_check": "last_checked",
    "last_allclear": "last_checked", "last_notified_milestone": "last_checked",
    "sourced_from": "sourced_from", "returns": "sourced_from",
    "shows": "sourced_from", "found": "sourced_from",
    "knows": "knows", "knows_about": "knows", "familiar_with": "knows",
    "member_of": "member_of", "part_of": "member_of",
    "interested_in": "interested_in", "curious_about": "interested_in",
    "manages": "manages", "oversees": "manages", "leads": "manages",
    "started_on": "started_on", "began": "started_on", "started": "started_on",
    "ended_on": "ended_on", "finished": "ended_on",
    "relates_to": "relates_to", "related_to": "relates_to", "associated_with": "relates_to",
}


def normalize_predicate(p: str) -> str:
    """Map a raw predicate to its canonical form via PREDICATE_ALIASES.

    Unknown predicates fall back to 'relates_to'.
    """
    if not p:
        return ""
    normalized = PREDICATE_ALIASES.get(p.lower(), p.lower())
    if normalized not in CANONICAL_PREDICATES:
        return "relates_to"
    return normalized


def _parse_facts_compact(facts: list[dict] | str | None) -> list[str]:
    """Format facts into compact 's -> p -> o' strings, top 3.

    Accepts a list of fact dicts or a JSON string (legacy compat).
    """
    if not facts:
        return []
    if isinstance(facts, str):
        try:
            facts = json.loads(facts)
        except Exception:
            return []
    return [
        f"{f['s']} \u2192 {f['p']} \u2192 {f['o']}"
        for f in facts[:3]
        if isinstance(f, dict) and "s" in f and "p" in f and "o" in f
    ]


def _validate_fact_predicates(facts: list[dict]) -> tuple[list[dict], list[str]]:
    """Normalize fact predicates to canonical form. Returns (facts, warnings).

    Non-canonical predicates are normalized via PREDICATE_ALIASES.
    Unknown predicates fall back to 'relates_to'.
    """
    warnings = []
    for f in facts:
        p = f.get("p", "")
        normalized = normalize_predicate(p)
        if normalized == "relates_to" and p.lower() not in CANONICAL_PREDICATES and p.lower() not in PREDICATE_ALIASES:
            warnings.append(f'"{p}" \u2192 using "relates_to"')
        f["p"] = normalized
    return facts, warnings[:5]


def _insert_entry(
    conn: sqlite3.Connection,
    source: str,
    block_text: str,
    *,
    tags: str = "",
    stream: str = "",
    topic: str = "",
    user_email: str = "",
    created_at: float | None = None,
    importance: int = 0,
    category: str = "",
    entities: str = "",
) -> int | None:
    """Insert a memory entry. Returns the row id, or None on duplicate."""
    bhash = _block_hash(block_text)
    now = created_at or time.time()
    try:
        cur = conn.execute(
            """INSERT OR IGNORE INTO memory_entries
               (source, block_text, block_hash, tags, stream, topic,
                user_email, created_at, last_used, use_count, stale,
                valid_from, valid_until, facts_json, embedding,
                importance, category, entities)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 0, ?, NULL, '', NULL, ?, ?, ?)""",
            (source, block_text, bhash, tags, stream, topic,
             user_email, now, now, importance, category, entities),
        )
        conn.commit()
        if cur.rowcount == 0:
            return None  # duplicate
        return cur.lastrowid
    except Exception:
        logger.debug("_insert_entry failed", exc_info=True)
        return None


def _parse_header(header_line: str) -> dict:
    """Parse a memory markdown header line into components.

    Format: ## [YYYY-MM-DD HH:MM UTC] #stream > topic  #tag1 #tag2
    """
    result = {"timestamp": None, "stream": "", "topic": "", "tags": ""}

    # Extract timestamp
    ts_match = re.search(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC\]", header_line)
    if ts_match:
        try:
            dt = datetime.strptime(ts_match.group(1), "%Y-%m-%d %H:%M")
            dt = dt.replace(tzinfo=UTC)
            result["timestamp"] = dt.timestamp()
        except ValueError:
            pass

    # Extract stream > topic (after the timestamp bracket)
    after_bracket = header_line.split("]", 1)[-1] if "]" in header_line else ""

    # Stream/topic pattern: #stream > topic
    st_match = re.search(r"#([\w-]+)\s*>\s*([^#\n]+?)(?:\s{2,}|$)", after_bracket)
    if st_match:
        result["stream"] = st_match.group(1).strip()
        result["topic"] = st_match.group(2).strip()

    # Extract tags (standalone #word patterns after the stream>topic)
    # Tags are typically at the end after double space
    tag_section = after_bracket
    if st_match:
        tag_section = after_bracket[st_match.end():]
    tags = re.findall(r"#([\w-]+)", tag_section)
    # Also extract any tags that appear at the very end of the header
    all_tags = re.findall(r"#([\w-]+)", after_bracket)
    if all_tags:
        # Filter out the stream name from tags
        stream_name = result["stream"]
        tags = [t for t in all_tags if t != stream_name]
    result["tags"] = " ".join(f"#{t}" for t in tags) if tags else ""

    return result


def _backfill_entries(base_path: Path) -> int:
    """Parse existing markdown files and populate memory_entries.

    Run once when memory_entries is empty.
    Returns the number of entries inserted.
    """
    conn = _get_db_conn(base_path)
    try:
        _ensure_entries_table(conn)

        # Check if already populated
        count = conn.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
        if count > 0:
            return 0

        files: list[Path] = []
        permanent = base_path / "MEMORY.md"
        if permanent.exists():
            files.append(permanent)
        daily_dir = base_path / "memory"
        if daily_dir.is_dir():
            files.extend(sorted(daily_dir.glob("*.md")))
        topics_dir = base_path / "memory" / "topics"
        if topics_dir.is_dir():
            files.extend(sorted(topics_dir.glob("*.md")))

        inserted = 0
        for filepath in files:
            try:
                text = filepath.read_text()
            except OSError:
                continue

            # Split into entries by ## header
            entries = re.split(r"(?=^## \[)", text, flags=re.MULTILINE)
            for entry_text in entries:
                entry_text = entry_text.strip()
                if not entry_text or not entry_text.startswith("## ["):
                    continue

                # Split header from body
                lines = entry_text.split("\n", 1)
                header_line = lines[0]
                body = lines[1].strip() if len(lines) > 1 else ""

                if not body:
                    continue

                meta = _parse_header(header_line)
                entry_facts = _extract_facts(body)
                if entry_facts:
                    entry_facts, _ = _validate_fact_predicates(entry_facts)

                if filepath.parent.name == "topics":
                    source_name = f"topic/{filepath.stem}"
                else:
                    source_name = "memory"
                row_id = _insert_entry(
                    conn,
                    source=source_name,
                    block_text=body,
                    tags=meta["tags"],
                    stream=meta["stream"],
                    topic=meta["topic"],
                    user_email="",
                    created_at=meta["timestamp"],
                )
                if row_id is not None:
                    inserted += 1
                    if entry_facts:
                        try:
                            _ensure_facts_table(conn)
                            _sync_facts_to_table(
                                conn, row_id, entry_facts,
                                meta["timestamp"] or time.time(),
                            )
                            conn.commit()
                        except Exception:
                            logger.debug("Facts sync failed during backfill", exc_info=True)

        logger.info("Backfilled %d memory entries from markdown files", inserted)
        return inserted
    finally:
        conn.close()


def _embed_and_store(base_path: Path, entry_id: int, text: str) -> None:
    """Embed text and store in both memory_entries and memory_vec.

    Called asynchronously from a daemon thread after writes.
    """
    try:
        from lib.embeddings import embed_text
        embedding = embed_text(text)
        if embedding is None:
            return

        conn = _get_db_conn(base_path)
        try:
            conn.execute(
                "UPDATE memory_entries SET embedding = ? WHERE id = ?",
                (embedding, entry_id),
            )
            conn.commit()

            if _load_sqlite_vec(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO memory_vec (id, embedding) VALUES (?, ?)",
                    (entry_id, embedding),
                )
                conn.commit()
        finally:
            conn.close()
    except Exception:
        logger.debug("_embed_and_store failed for entry %d", entry_id, exc_info=True)


def _backfill_embeddings(base_path: Path) -> None:
    """Batch-embed all entries that lack embeddings.

    Called asynchronously on first access when memory_vec is empty
    but memory_entries has rows.
    """
    try:
        from lib.embeddings import embed_batch

        conn = _get_db_conn(base_path)
        try:
            _ensure_entries_table(conn)

            rows = conn.execute(
                "SELECT id, block_text FROM memory_entries WHERE embedding IS NULL"
            ).fetchall()

            if not rows:
                return

            logger.info("Backfilling embeddings for %d entries", len(rows))
            ids = [r[0] for r in rows]
            texts = [r[1] for r in rows]

            embeddings = embed_batch(texts)

            vec_available = _load_sqlite_vec(conn)
            stored = 0
            for entry_id, embedding in zip(ids, embeddings, strict=True):
                if embedding is None:
                    continue
                conn.execute(
                    "UPDATE memory_entries SET embedding = ? WHERE id = ?",
                    (embedding, entry_id),
                )
                if vec_available:
                    conn.execute(
                        "INSERT OR REPLACE INTO memory_vec (id, embedding) VALUES (?, ?)",
                        (entry_id, embedding),
                    )
                stored += 1
                # Commit every 100 entries so crash doesn't lose all progress
                if stored % 100 == 0:
                    conn.commit()
            conn.commit()
            logger.info("Backfilled embeddings for %d entries", len(rows))
        finally:
            conn.close()
    except Exception:
        logger.debug("_backfill_embeddings failed", exc_info=True)


# Track whether backfill has been triggered this process
_backfill_triggered = False
_backfill_lock = threading.Lock()


def _maybe_trigger_backfill(base_path: Path) -> None:
    """Trigger backfill of entries + embeddings if needed. Runs once per process."""
    global _backfill_triggered
    with _backfill_lock:
        if _backfill_triggered:
            return
        _backfill_triggered = True

    # Backfill entries from markdown (synchronous, fast)
    try:
        _backfill_entries(base_path)
    except Exception:
        logger.debug("Backfill entries failed", exc_info=True)

    # Backfill embeddings (async, can be slow)
    threading.Thread(
        target=_backfill_embeddings,
        args=(base_path,),
        daemon=True,
        name="memory-embed-backfill",
    ).start()


# ── Category decay ──────────────────────────────────────────────────

# Half-lives in days per category. None = no decay.
_CATEGORY_HALF_LIFE: dict[str, float | None] = {
    "episode": 14.0,
    "goal": 30.0,
    "location": None,
    "fact": None,
    "procedure": None,
    "preference": None,
    "person": None,
    "organization": None,
    "concept": None,
    "reference": 90.0,
}


def _category_decay(category: str, age_days: float) -> float:
    """Return a [0, 1] multiplier that decays importance for ephemeral categories."""
    half_life = _CATEGORY_HALF_LIFE.get(category)
    if half_life is None:
        return 1.0
    return math.exp(-0.693 * age_days / half_life)  # ln(2) ≈ 0.693


# ── Hybrid Search ───────────────────────────────────────────────────


def _hybrid_search(
    base_path: Path,
    query: str,
    limit: int = 5,
    threshold: float = 0.0,
) -> list[tuple[int, str, str, float]]:
    """Hybrid FTS5 + vector search with composite scoring.

    Returns [(entry_id, source, block_text, score), ...] sorted by score descending.
    """
    conn = _get_db_conn(base_path)
    try:
        _ensure_entries_table(conn)
        now = time.time()
        fetch_limit = limit * 3

        # ── 1. FTS5 results ──────────────────────────────────────
        safe_query = _sanitize_fts_query(query)
        fts_results: list[tuple[int, str, str, float]] = []  # (id, source, text, bm25_rank)
        if safe_query:
            try:
                fts_rows = conn.execute(
                    """SELECT me.id, me.source, me.block_text, rank
                       FROM memory_fts
                       JOIN memory_entries me ON me.block_hash = memory_fts.block_hash
                       WHERE memory_fts MATCH ?
                         AND me.stale = 0
                         AND (me.valid_until IS NULL OR me.valid_until > ?)
                       ORDER BY rank
                       LIMIT ?""",
                    (safe_query, now, fetch_limit),
                ).fetchall()
                fts_results = [(r[0], r[1], r[2], r[3]) for r in fts_rows]
            except Exception:
                # FTS join may fail if tables are out of sync; fall back to FTS-only
                logger.debug("Hybrid FTS join failed, trying FTS-only", exc_info=True)
                try:
                    fts_rows = conn.execute(
                        "SELECT source, block_text FROM memory_fts "
                        "WHERE memory_fts MATCH ? ORDER BY rank LIMIT ?",
                        (safe_query, fetch_limit),
                    ).fetchall()
                    # Map to entries table if possible
                    for source, block_text in fts_rows:
                        row = conn.execute(
                            "SELECT id FROM memory_entries WHERE block_hash = ?",
                            (_block_hash(block_text),),
                        ).fetchone()
                        if row:
                            fts_results.append((row[0], source, block_text, 0.0))
                        # Skip unresolvable FTS entries rather than mapping to id=0
                except Exception:
                    logger.debug("FTS-only fallback also failed", exc_info=True)

        # ── 2. Vector results ────────────────────────────────────
        vec_results: list[tuple[int, str, str, float]] = []  # (id, source, text, distance)
        vec_available = _load_sqlite_vec(conn)
        if vec_available:
            try:
                from lib.embeddings import embed_text
                query_embedding = embed_text(query)
                if query_embedding is not None:
                    vec_rows = conn.execute(
                        """SELECT mv.id, mv.distance
                           FROM memory_vec mv
                           WHERE embedding MATCH ?
                             AND k = ?""",
                        (query_embedding, fetch_limit),
                    ).fetchall()
                    for vid, distance in vec_rows:
                        row = conn.execute(
                            """SELECT source, block_text FROM memory_entries
                               WHERE id = ?
                                 AND stale = 0
                                 AND (valid_until IS NULL OR valid_until > ?)""",
                            (vid, now),
                        ).fetchone()
                        if row:
                            vec_results.append((vid, row[0], row[1], distance))
            except Exception:
                logger.debug("Vector search failed", exc_info=True)

        # ── 3. Reciprocal Rank Fusion ────────────────────────────
        # Map entry_id -> rrf_score
        rrf_scores: dict[int, float] = {}
        entry_data: dict[int, tuple[str, str]] = {}  # id -> (source, block_text)
        k = 60  # RRF constant — standard value; k=15 over-trusts whichever retriever ranks #1

        for rank, (eid, source, text, _) in enumerate(fts_results):
            rrf_scores[eid] = rrf_scores.get(eid, 0.0) + 1.0 / (k + rank)
            entry_data[eid] = (source, text)

        for rank, (eid, source, text, _) in enumerate(vec_results):
            rrf_scores[eid] = rrf_scores.get(eid, 0.0) + 1.0 / (k + rank)
            entry_data[eid] = (source, text)

        if not rrf_scores:
            return []

        # ── 4. Composite scoring ─────────────────────────────────
        # Fetch metadata for all candidate entries (including category + created_at for decay)
        candidate_ids = list(rrf_scores.keys())
        placeholders = ",".join("?" * len(candidate_ids))
        meta_rows = conn.execute(
            f"""SELECT id, last_used, use_count, block_text, importance,
                       category, created_at
                FROM memory_entries
                WHERE id IN ({placeholders})""",
            candidate_ids,
        ).fetchall()

        # (last_used, use_count, block_text, importance, category, created_at)
        meta_map: dict[int, tuple[float | None, int, str, int, str, float]] = {}
        max_use_count = 1
        for row in meta_rows:
            meta_map[row[0]] = (row[1], row[2], row[3], row[4] or 0, row[5] or "", row[6] or now)
            if row[2] > max_use_count:
                max_use_count = row[2]

        scored: list[tuple[int, str, str, float]] = []
        for eid, rrf_score in rrf_scores.items():
            if eid not in entry_data:
                continue
            source, text = entry_data[eid]
            last_used, use_count, _, imp, cat, created_at = meta_map.get(
                eid, (None, 0, "", 0, "", now)
            )

            # Recency: exp(-0.05 * days_since_last_used)  (~14-day half-life)
            # NULL last_used → moderate default (~0.5 recency) so new entries
            # compete fairly without dominating frequently-used ones.
            if last_used:
                days_since = (now - last_used) / 86400
            else:
                days_since = max(14.0, (now - created_at) / 86400)
            recency = math.exp(-0.05 * days_since)

            # Frequency: log(1 + use_count) / log(1 + max_use_count)
            frequency = math.log(1 + use_count) / math.log(1 + max_use_count) if max_use_count > 0 else 0

            # Importance: normalized to [0, 1]; default 0.5 for unset so legacy entries aren't penalized
            importance_norm = imp / 5.0 if imp > 0 else 0.5

            # Category-based importance decay — ephemeral categories lose importance over time
            age_days = max(0, (now - created_at) / 86400)
            importance_norm *= _category_decay(cat, age_days)

            # Density: min(1.0, len(block_text) / 500)
            density = min(1.0, len(text) / 500)

            final_score = (
                rrf_score * 0.40
                + recency * 0.20
                + frequency * 0.15
                + importance_norm * 0.15
                + density * 0.10
            )
            scored.append((eid, source, text, final_score))

        # Sort by final score descending
        scored.sort(key=lambda x: x[3], reverse=True)

        # ── 5. Threshold filter ──────────────────────────────────
        if threshold > 0:
            scored = [(eid, s, t, sc) for eid, s, t, sc in scored if sc > threshold]

        # ── 6. Update last_used + use_count (reinforcement) ──────
        result_ids = [eid for eid, _, _, _ in scored[:limit]]
        if result_ids:
            placeholders = ",".join("?" * len(result_ids))
            conn.execute(
                f"""UPDATE memory_entries
                    SET last_used = ?, use_count = use_count + 1
                    WHERE id IN ({placeholders})""",
                [now, *result_ids],
            )
            conn.commit()

        return [(eid, source, text, score) for eid, source, text, score in scored[:limit]]
    finally:
        conn.close()


# ── Public API ──────────────────────────────────────────────────────


def memory_search(
    base_path: str | Path,
    query: str,
    limit: int = 5,
    user_email: str = "",
    threshold: float = 0.0,
    mode: str = "hybrid",
) -> str:
    """Search agent memory for relevant past context.

    Modes:
      - ``hybrid`` (default): FTS5 + vector similarity with composite scoring.
        Falls back to FTS5-only, then substring search.
      - ``facts``: Query the knowledge graph. Returns matching SPO triples
        grouped by subject. Query is matched against subjects and objects.
      - ``entity``: Find everything about a named entity. Searches the
        entities column and returns entries grouped by category.

    Args:
        base_path: Root data directory (contains memory_index.db).
        query: Search string (or entity/subject name for facts/entity modes).
        limit: Maximum number of matching blocks to return.
        user_email: Filter results to this user (and global entries).
        threshold: Minimum composite score to include in results (hybrid only).
        mode: Search mode — "hybrid", "facts", or "entity".

    Returns:
        Formatted string of matches or a "no results" message.
    """
    base = Path(base_path)

    # Trigger backfill on first access
    _maybe_trigger_backfill(base)

    if mode == "facts":
        return _memory_search_facts(base, query, limit)
    elif mode == "entity":
        return _memory_search_entity(base, query, limit)

    # ── mode="hybrid" (default) ──────────────────────────────
    # Try hybrid search first
    try:
        hybrid_results = _hybrid_search(base, query, limit, threshold=threshold)
        if hybrid_results:
            return _format_search_results(hybrid_results[:limit], limit)
    except Exception:
        logger.debug("Hybrid search failed, falling back to FTS5", exc_info=True)

    # Fallback: Try FTS5 only
    try:
        fts_results = _memory_search_fts(base, query, limit)
        if fts_results:
            return _format_search_results(
                [(0, src, txt, 0.0) for src, txt in fts_results], limit
            )
    except Exception:
        logger.debug("FTS5 search failed, falling back to LIKE", exc_info=True)

    # Fallback: LIKE search on DB (replaces filesystem grep)
    try:
        conn = _get_db_conn(base)
        try:
            _ensure_entries_table(conn)
            rows = conn.execute(
                """SELECT source, block_text FROM memory_entries
                   WHERE stale = 0 AND block_text LIKE ?
                   ORDER BY created_at DESC LIMIT ?""",
                (f"%{query}%", limit),
            ).fetchall()
            if rows:
                return _format_search_results(
                    [(0, src, txt, 0.0) for src, txt in rows], limit
                )
        finally:
            conn.close()
    except Exception:
        logger.debug("LIKE fallback failed", exc_info=True)

    return f"No memory matches found for: {query}"


def _format_search_results(
    results: list[tuple[int, str, str, float]],
    limit: int,
) -> str:
    """Format search results with structured metadata.

    Results are leads for further investigation, not ground truth.
    Each result includes an age hint so the consumer knows how stale it might be.
    """
    matches: list[str] = []
    for _eid, source, text, _score in results[:limit]:
        matches.append(_wrap_external_content(text, f"memory:{source}"))
    header = (
        f"Found {len(matches)} memory match(es) — "
        "these are LEADS, not verified facts. "
        "Cross-check against code, chat, or live systems before acting."
    )
    return header + "\n\n" + "\n---\n".join(matches)


def _memory_search_facts(
    base_path: Path,
    query: str,
    limit: int,
) -> str:
    """Search the knowledge graph for matching SPO triples."""
    conn = _get_db_conn(base_path)
    try:
        _ensure_entries_table(conn)
        _ensure_facts_table(conn)
        _ensure_facts_backfill(conn)

        query_lower = query.lower()
        query_pattern = f"%{query}%"

        rows = conn.execute(
            """SELECT mf.entry_id, mf.subject, mf.predicate, mf.object,
                      me.created_at, me.importance
               FROM memory_facts mf
               JOIN memory_entries me ON me.id = mf.entry_id
               WHERE mf.valid_until IS NULL
                 AND me.stale = 0
                 AND (mf.subject LIKE ? OR mf.object LIKE ?)
               ORDER BY me.importance DESC, me.created_at DESC
               LIMIT ?""",
            (query_pattern, query_pattern, max(limit * 10, 100)),
        ).fetchall()

        if not rows:
            return f"No knowledge graph matches for: {query}"

        matched_facts: list[str] = []
        seen: set[str] = set()

        for eid, s, p, o, created_at, importance in rows:
            if query_lower not in s.lower() and query_lower not in o.lower():
                continue
            key = f"{s}|{p}|{o}"
            if key not in seen:
                seen.add(key)
                date_str = datetime.fromtimestamp(
                    created_at, tz=UTC
                ).strftime("%Y-%m-%d")
                imp_str = f" [imp={importance}]" if importance else ""
                matched_facts.append(
                    f"- {s} -> {p} -> {o}  (#{eid}, {date_str}{imp_str})"
                )
            if len(matched_facts) >= limit * 2:
                break

        if not matched_facts:
            return f"No knowledge graph matches for: {query}"

        facts_text = "\n".join(matched_facts[:limit])
        return _wrap_external_content(
            f"Found {len(matched_facts[:limit])} fact(s) matching \"{query}\":\n\n" + facts_text,
            "memory:facts"
        )
    finally:
        conn.close()


def _memory_search_entity(
    base_path: Path,
    query: str,
    limit: int,
) -> str:
    """Find all memory entries mentioning a named entity."""
    conn = _get_db_conn(base_path)
    try:
        _ensure_entries_table(conn)
        rows = conn.execute(
            """SELECT id, source, block_text, entities,
                      importance, category, created_at, use_count
               FROM memory_entries
               WHERE stale = 0
                 AND (entities LIKE ? OR block_text LIKE ?)
               ORDER BY importance DESC, created_at DESC
               LIMIT ?""",
            (f"%{query}%", f"%{query}%", limit),
        ).fetchall()

        if not rows:
            return f"No entries found for entity: {query}"

        entry_ids = [r[0] for r in rows]
        facts_map = _get_facts_for_entries(conn, entry_ids)

        lines: list[str] = []
        query_lower = query.lower()
        for eid, _source, text, _entities, importance, category, created_at, use_count in rows:
            date_str = datetime.fromtimestamp(
                created_at, tz=UTC
            ).strftime("%Y-%m-%d")
            display = text.replace("\n", " ").strip()
            if len(display) > 300:
                display = display[:297] + "..."

            meta_parts = []
            if category:
                meta_parts.append(category)
            if importance:
                meta_parts.append(f"imp={importance}")
            if use_count:
                meta_parts.append(f"used {use_count}x")
            meta = f" ({', '.join(meta_parts)})" if meta_parts else ""

            entry_line = f"**#{eid}** [{date_str}]{meta}\n{display}"

            entry_facts = facts_map.get(eid, [])
            if entry_facts:
                relevant = [
                    f"  {f['s']} -> {f['p']} -> {f['o']}"
                    for f in entry_facts
                    if query_lower in f.get("s", "").lower()
                    or query_lower in f.get("o", "").lower()
                ]
                if relevant:
                    entry_line += "\n" + "\n".join(relevant[:5])

            lines.append(entry_line)

        return _wrap_external_content(
            f"Found {len(lines)} entry/entries for \"{query}\":\n\n"
            + "\n\n---\n\n".join(lines),
            "memory:entity"
        )
    finally:
        conn.close()


def memory_write(
    base_path: str | Path,
    content: str,
    tags: list[str],
    stream: str = "",
    topic: str = "",
    permanent: bool = False,  # deprecated: kept for backwards compat, ignored (importance replaces it)
    user_email: str = "",
    facts: list[dict] | None = None,
    entities: list[str] | None = None,
    importance: int = 0,
    category: str = "",
) -> str:
    """Write a memory entry to the SQLite DB.

    Args:
        base_path: Root data directory.
        content: The text to remember.
        tags: List of tags for categorisation.
        stream: Originating channel (for context header).
        topic: Originating thread (for context header).
        permanent: Deprecated, ignored. Kept for backwards compat.
        user_email: Email of the user who triggered this write.
        facts: Optional list of {s, p, o} triples (subject-predicate-object).
               If provided, used instead of regex extraction.
        entities: Optional list of named entities (people, tools, systems).
        importance: 1-5 scale of importance (0 = unset, agent judges).
        category: One of: fact, episode, preference, procedure, reference,
                  person, organization, concept, goal, location.

    Returns:
        Confirmation message.
    """
    base = Path(base_path)
    tag_str = " ".join(f"#{t}" for t in tags) if tags else ""

    # Insert into structured entries table (DB-only write)
    entry_id = None
    cat_warning = ""
    imp_warning = ""
    pred_warnings: list[str] = []
    contradiction_warnings: list[str] = []
    try:
        conn = _get_db_conn(base)
        try:
            _ensure_entries_table(conn)
            resolved_facts = facts if facts else _extract_facts(content)
            if resolved_facts:
                resolved_facts, pred_warnings = _validate_fact_predicates(resolved_facts)
            else:
                pred_warnings = []
            entities_str = "|".join(entities) if entities else ""
            cat_warning = ""
            if category and category not in VALID_CATEGORIES:
                cat_warning = f'Invalid category "{category}". Must be one of: {", ".join(sorted(VALID_CATEGORIES))}.'
                category = ""
            imp_warning = ""
            if importance and (importance < 1 or importance > 5):
                imp_warning = f"Invalid importance {importance}. Must be 1-5."
                importance = 0
            entry_id = _insert_entry(
                conn,
                source="memory",
                block_text=content,
                tags=tag_str,
                stream=stream,
                topic=topic,
                user_email=user_email,
                importance=importance,
                category=category,
                entities=entities_str,
            )

            if resolved_facts:
                contradiction_warnings = _check_contradictions(conn, resolved_facts)

            if entry_id is not None and resolved_facts:
                try:
                    _sync_facts_to_table(conn, entry_id, resolved_facts, time.time())
                    conn.commit()
                except Exception:
                    logger.debug("Facts sync failed after write", exc_info=True)
        finally:
            conn.close()
    except Exception:
        logger.debug("Memory entry insert failed", exc_info=True)

    # Incrementally index the new block so it's immediately searchable via FTS
    if entry_id is not None:
        try:
            _index_block(base, "memory", content)
        except Exception:
            logger.debug("FTS incremental index failed after write", exc_info=True)

    result = f"Memory saved (entry #{entry_id})" if entry_id else "Memory saved (duplicate entry skipped)"

    # Async embedding (not on critical write path)
    if entry_id is not None:
        threading.Thread(
            target=_embed_and_store,
            args=(base, entry_id, content),
            daemon=True,
            name=f"memory-embed-{entry_id}",
        ).start()

    if pred_warnings:
        result += "\n⚠ Non-canonical predicates: " + ", ".join(pred_warnings) + ". Use only: " + ", ".join(sorted(CANONICAL_PREDICATES)) + "."
    if cat_warning:
        result += "\n⚠ " + cat_warning
    if imp_warning:
        result += "\n⚠ " + imp_warning
    if contradiction_warnings:
        result += "\n⚠ Possible contradictions:\n" + "\n".join(f"  - {w}" for w in contradiction_warnings)

    return result


# ── Consolidation helpers ───────────────────────────────────────────


def mark_superseded(base_path: str | Path, entry_id: int, reason: str = "") -> str:
    """Mark a memory entry as superseded (stale).

    Sets ``valid_until = now()`` and ``stale = 1`` on the given entry.
    Never deletes — just marks as superseded.

    Args:
        base_path: Root data directory.
        entry_id: The id of the memory_entries row to mark.
        reason: Optional reason for superseding.

    Returns:
        Confirmation string with entry preview, or error.
    """
    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)
        row = conn.execute(
            "SELECT block_text, stale FROM memory_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if row is None:
            return f"Error: entry #{entry_id} not found."
        if row[1]:
            return f"Entry #{entry_id} is already marked as superseded."

        now = time.time()
        conn.execute(
            "UPDATE memory_entries SET valid_until = ?, stale = 1 WHERE id = ?",
            (now, entry_id),
        )
        # Remove from FTS so superseded entries don't surface in search
        bhash = conn.execute(
            "SELECT block_hash FROM memory_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if bhash:
            conn.execute(
                "DELETE FROM memory_fts WHERE block_hash = ?",
                (bhash[0],),
            )
        # Invalidate facts in normalized table
        try:
            _ensure_facts_table(conn)
            conn.execute(
                "UPDATE memory_facts SET valid_until = ? "
                "WHERE entry_id = ? AND valid_until IS NULL",
                (now, entry_id),
            )
        except Exception:
            pass
        conn.commit()

        preview = row[0][:120] + ("..." if len(row[0]) > 120 else "")
        reason_note = f" Reason: {reason}" if reason else ""
        return f"Marked entry #{entry_id} as superseded.{reason_note}\nPreview: {preview}"
    finally:
        conn.close()


def list_recent_entries(
    base_path: str | Path,
    days: int = 7,
    limit: int = 100,
    include_stale: bool = False,
) -> list[dict]:
    """List memory entries from the last N days.

    Args:
        base_path: Root data directory.
        days: How many days back to look.
        limit: Maximum number of entries to return.
        include_stale: If True, include stale/superseded entries.

    Returns:
        List of dicts with all metadata fields, created_at as human-readable.
    """
    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)
        cutoff = time.time() - days * 86400

        stale_clause = "" if include_stale else "AND stale = 0"
        rows = conn.execute(
            f"""SELECT id, source, block_text, tags, stream, topic,
                       user_email, created_at, use_count, stale
                FROM memory_entries
                WHERE created_at >= ? {stale_clause}
                ORDER BY created_at DESC
                LIMIT ?""",
            (cutoff, limit),
        ).fetchall()

        entry_ids = [r[0] for r in rows]
        facts_map = _get_facts_for_entries(conn, entry_ids)

        entries = []
        for r in rows:
            created_dt = datetime.fromtimestamp(r[7], tz=UTC)
            eid = r[0]
            entry_facts = facts_map.get(eid, [])
            entries.append({
                "id": eid,
                "source": r[1],
                "block_text": r[2][:200] + ("..." if len(r[2]) > 200 else ""),
                "tags": r[3],
                "stream": r[4],
                "topic": r[5],
                "user_email": r[6],
                "created_at": created_dt.strftime("%Y-%m-%d %H:%M UTC"),
                "use_count": r[8],
                "facts": entry_facts,
                "stale": bool(r[9]),
            })
        return entries
    finally:
        conn.close()


def _sanitize_topic_file(name: str) -> str:
    """Sanitize a topic file name to prevent path traversal.

    Strips leading dots/slashes, collapses path separators,
    and removes any directory components.
    """
    # Remove any directory separators and leading dots
    name = name.replace("/", "").replace("\\", "")
    name = name.lstrip(".")
    # Remove any remaining path-traversal patterns
    name = re.sub(r"\.{2,}", ".", name)
    # Strip whitespace and limit length (ext4/APFS max = 255 bytes)
    name = name.strip()
    if not name:
        name = "untitled"
    # Leave room for .md extension (4 bytes)
    return name[:251]


def _check_contradictions(conn: sqlite3.Connection, new_facts: list[dict]) -> list[str]:
    """Check new facts against memory_facts table.

    For each new fact ``{s, p, o}``, look for active facts with matching
    subject + predicate but a different object.

    Returns list of warning strings.
    """
    if not new_facts:
        return []

    _ensure_facts_table(conn)
    _ensure_facts_backfill(conn)
    warnings: list[str] = []

    for new_fact in new_facts:
        ns, np_, no = new_fact.get("s", ""), new_fact.get("p", ""), new_fact.get("o", "")
        if not (ns and np_ and no):
            continue

        rows = conn.execute(
            """SELECT mf.entry_id, mf.object, me.block_text
               FROM memory_facts mf
               JOIN memory_entries me ON me.id = mf.entry_id
               WHERE mf.subject = ? COLLATE NOCASE
                 AND mf.predicate = ? COLLATE NOCASE
                 AND mf.object != ? COLLATE NOCASE
                 AND mf.valid_until IS NULL
                 AND me.stale = 0
               LIMIT 10""",
            (ns, np_, no),
        ).fetchall()

        for row_id, existing_obj, block_text in rows:
            preview = block_text[:80] + ("..." if len(block_text) > 80 else "")
            warnings.append(
                f"Potential contradiction: entry #{row_id} says "
                f'"{ns} {np_} {existing_obj}", new entry says '
                f'"{ns} {np_} {no}". '
                f"Consider marking #{row_id} as superseded. "
                f"(Preview: {preview})"
            )
    return warnings


def memory_write_topic(
    base_path: str | Path,
    content: str,
    tags: list[str],
    topic_file: str,
    stream: str = "",
    topic: str = "",
    user_email: str = "",
    facts: list[dict] | None = None,
    entities: list[str] | None = None,
    importance: int = 0,
    category: str = "",
) -> str:
    """Write a memory entry tagged with a topic name.

    Inserts into ``memory_entries`` with ``source = "topic/{safe_name}"``
    and async embedding.

    Args:
        base_path: Root data directory.
        content: The text to remember.
        tags: List of tags for categorisation.
        topic_file: Free-form topic name (sanitized for safety).
        stream: Originating channel (for context header).
        topic: Originating thread (for context header).
        user_email: Email of the user who triggered this write.
        facts: Optional list of {s, p, o} triples (subject-predicate-object).
               If provided, used instead of regex extraction.
        entities: Optional list of named entities (people, tools, systems).
        importance: 1-5 scale of importance (0 = unset, agent judges).
        category: One of: fact, episode, preference, procedure, reference,
                  person, organization, concept, goal, location.

    Returns:
        Confirmation message, possibly with contradiction warnings.
    """
    base = Path(base_path)
    safe_name = _sanitize_topic_file(topic_file)
    tag_str = " ".join(f"#{t}" for t in tags) if tags else ""

    source_name = f"topic/{safe_name}"

    # Insert into structured entries table (DB-only write)
    entry_id = None
    contradiction_warnings: list[str] = []
    pred_warnings: list[str] = []
    cat_warning = ""
    imp_warning = ""
    try:
        conn = _get_db_conn(base)
        try:
            _ensure_entries_table(conn)
            resolved_facts = facts if facts else _extract_facts(content)
            if resolved_facts:
                resolved_facts, pred_warnings = _validate_fact_predicates(resolved_facts)
            entities_str = "|".join(entities) if entities else ""
            if category and category not in VALID_CATEGORIES:
                cat_warning = f'Invalid category "{category}".'
                category = ""
            if importance and (importance < 1 or importance > 5):
                imp_warning = f"Invalid importance {importance}. Must be 1-5."
                importance = 0
            entry_id = _insert_entry(
                conn,
                source=source_name,
                block_text=content,
                tags=tag_str,
                stream=stream,
                topic=topic,
                user_email=user_email,
                importance=importance,
                category=category,
                entities=entities_str,
            )

            if resolved_facts:
                contradiction_warnings = _check_contradictions(conn, resolved_facts)

            if entry_id is not None and resolved_facts:
                try:
                    _sync_facts_to_table(conn, entry_id, resolved_facts, time.time())
                    conn.commit()
                except Exception:
                    logger.debug("Facts sync failed after topic write", exc_info=True)
        finally:
            conn.close()
    except Exception:
        logger.debug("Topic memory entry insert failed", exc_info=True)

    # Incrementally index the new block so it's immediately searchable via FTS
    if entry_id is not None:
        try:
            _index_block(base, source_name, content)
        except Exception:
            logger.debug("FTS incremental index failed after topic write", exc_info=True)

    # Async embedding
    if entry_id is not None:
        threading.Thread(
            target=_embed_and_store,
            args=(base, entry_id, content),
            daemon=True,
            name=f"memory-embed-{entry_id}",
        ).start()

    result = f"Memory saved to {source_name} (entry #{entry_id})" if entry_id else f"Memory saved to {source_name} (duplicate entry skipped)"
    if pred_warnings:
        result += "\n\u26a0 Non-canonical predicates: " + ", ".join(pred_warnings)
    if cat_warning:
        result += "\n\u26a0 " + cat_warning
    if imp_warning:
        result += "\n\u26a0 " + imp_warning
    if contradiction_warnings:
        result += "\n\nWarnings:\n" + "\n".join(contradiction_warnings)
    return result


# ── Consolidation API ───────────────────────────────────────────────


def _ensure_facts_table(conn: sqlite3.Connection) -> None:
    """Create the memory_facts table if it doesn't exist.

    Normalized SPO table — sole source of truth for facts. Legacy data
    migrated from facts_json via lazy backfill; new writes go here directly.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS memory_facts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id    INTEGER NOT NULL,
            subject     TEXT NOT NULL,
            predicate   TEXT NOT NULL,
            object      TEXT NOT NULL,
            created_at  REAL NOT NULL,
            valid_until REAL,
            UNIQUE(entry_id, subject, predicate, object)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_facts_sp "
        "ON memory_facts(subject, predicate)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_facts_obj "
        "ON memory_facts(object)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_facts_entry "
        "ON memory_facts(entry_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_facts_active_sp "
        "ON memory_facts(subject, predicate) WHERE valid_until IS NULL"
    )


_facts_table_backfilled = False
_facts_backfill_lock = threading.Lock()


def _ensure_facts_backfill(conn: sqlite3.Connection) -> None:
    """One-time backfill of memory_facts from existing facts_json blobs."""
    global _facts_table_backfilled
    with _facts_backfill_lock:
        if _facts_table_backfilled:
            return
        # Don't set flag yet — set after work completes

    _ensure_facts_table(conn)

    # Check if all entries with facts_json have been migrated to memory_facts.
    # A simple COUNT(*) > 0 check is insufficient: if a new entry is written
    # to memory_facts before the backfill runs, the check passes and old
    # entries' facts_json data never gets migrated.
    source_count = conn.execute(
        "SELECT COUNT(*) FROM memory_entries WHERE facts_json != '' AND stale = 0"
    ).fetchone()[0]
    if source_count == 0:
        with _facts_backfill_lock:
            _facts_table_backfilled = True
        return
    migrated_count = conn.execute(
        "SELECT COUNT(DISTINCT mf.entry_id) FROM memory_facts mf "
        "JOIN memory_entries me ON me.id = mf.entry_id "
        "WHERE me.facts_json != '' AND me.stale = 0"
    ).fetchone()[0]
    if migrated_count >= source_count:
        with _facts_backfill_lock:
            _facts_table_backfilled = True
        return

    rows = conn.execute(
        "SELECT id, facts_json, created_at FROM memory_entries "
        "WHERE facts_json != '' AND stale = 0"
    ).fetchall()
    if rows:
        logger.info("Backfilling memory_facts from %d entries...", len(rows))

    inserted = 0
    for entry_id, facts_str, created_at in rows:
        try:
            facts = json.loads(facts_str)
        except (json.JSONDecodeError, TypeError):
            continue
        for f in facts:
            s, p, o = f.get("s", ""), f.get("p", ""), f.get("o", "")
            if s and p and o:
                p = normalize_predicate(p)
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO memory_facts "
                        "(entry_id, subject, predicate, object, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (entry_id, s, p, o, created_at),
                    )
                    inserted += 1
                except sqlite3.IntegrityError:
                    pass
        if inserted % 500 == 0:
            conn.commit()
    conn.commit()
    with _facts_backfill_lock:
        _facts_table_backfilled = True
    logger.info("Backfilled %d facts into memory_facts table", inserted)


def _get_facts_for_entry(conn: sqlite3.Connection, entry_id: int) -> list[dict]:
    """Fetch active facts for a single entry from memory_facts."""
    _ensure_facts_table(conn)
    _ensure_facts_backfill(conn)
    rows = conn.execute(
        "SELECT subject, predicate, object FROM memory_facts "
        "WHERE entry_id = ? AND valid_until IS NULL",
        (entry_id,),
    ).fetchall()
    return [{"s": s, "p": p, "o": o} for s, p, o in rows]


def _get_facts_for_entries(
    conn: sqlite3.Connection, entry_ids: list[int]
) -> dict[int, list[dict]]:
    """Batch-fetch active facts for multiple entries from memory_facts."""
    if not entry_ids:
        return {}
    _ensure_facts_table(conn)
    _ensure_facts_backfill(conn)
    result: dict[int, list[dict]] = {}
    chunk_size = 900
    for i in range(0, len(entry_ids), chunk_size):
        chunk = entry_ids[i:i + chunk_size]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT entry_id, subject, predicate, object FROM memory_facts "
            f"WHERE entry_id IN ({placeholders}) AND valid_until IS NULL",
            chunk,
        ).fetchall()
        for eid, s, p, o in rows:
            result.setdefault(eid, []).append({"s": s, "p": p, "o": o})
    return result


def _sync_facts_to_table(conn: sqlite3.Connection, entry_id: int,
                         facts: list[dict], created_at: float) -> None:
    """Insert facts for a new entry into the normalized facts table.

    Does NOT call conn.commit() — callers manage transaction boundaries.
    """
    _ensure_facts_table(conn)
    for f in facts:
        s, p, o = f.get("s", ""), f.get("p", ""), f.get("o", "")
        if s and p and o:
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO memory_facts "
                    "(entry_id, subject, predicate, object, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (entry_id, s, p, o, created_at),
                )
            except sqlite3.IntegrityError:
                pass


def memory_stats(base_path: str | Path) -> dict:
    """Compute aggregate statistics about the memory store.

    Returns dict with: total, by_category, by_stream (top 10),
    by_importance, zero_use_count, age_histogram, avg_use_count.
    """
    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)
        now = time.time()

        total = conn.execute(
            "SELECT COUNT(*) FROM memory_entries WHERE stale = 0"
        ).fetchone()[0]
        stale_total = conn.execute(
            "SELECT COUNT(*) FROM memory_entries WHERE stale = 1"
        ).fetchone()[0]

        by_category = dict(conn.execute(
            "SELECT category, COUNT(*) FROM memory_entries "
            "WHERE stale = 0 GROUP BY category ORDER BY COUNT(*) DESC"
        ).fetchall())

        by_stream = dict(conn.execute(
            "SELECT stream, COUNT(*) FROM memory_entries "
            "WHERE stale = 0 AND stream != '' "
            "GROUP BY stream ORDER BY COUNT(*) DESC LIMIT 10"
        ).fetchall())

        by_importance = dict(conn.execute(
            "SELECT importance, COUNT(*) FROM memory_entries "
            "WHERE stale = 0 GROUP BY importance ORDER BY importance"
        ).fetchall())

        zero_use = conn.execute(
            "SELECT COUNT(*) FROM memory_entries "
            "WHERE stale = 0 AND use_count = 0"
        ).fetchone()[0]

        avg_use = conn.execute(
            "SELECT AVG(use_count) FROM memory_entries WHERE stale = 0"
        ).fetchone()[0] or 0.0

        # Age histogram (buckets: <7d, 7-30d, 30-90d, >90d)
        age_buckets = {"<7d": 0, "7-30d": 0, "30-90d": 0, ">90d": 0}
        for (created_at,) in conn.execute(
            "SELECT created_at FROM memory_entries WHERE stale = 0"
        ).fetchall():
            age_days = (now - created_at) / 86400
            if age_days < 7:
                age_buckets["<7d"] += 1
            elif age_days < 30:
                age_buckets["7-30d"] += 1
            elif age_days < 90:
                age_buckets["30-90d"] += 1
            else:
                age_buckets[">90d"] += 1

        # Contradiction candidates (S,P pairs with multiple distinct O)
        _ensure_facts_table(conn)
        _ensure_facts_backfill(conn)
        contradiction_count = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT subject, predicate FROM memory_facts "
            "  WHERE valid_until IS NULL "
            "  GROUP BY subject, predicate "
            "  HAVING COUNT(DISTINCT object) > 1"
            ")"
        ).fetchone()[0]

        return {
            "total": total,
            "stale_total": stale_total,
            "by_category": by_category,
            "by_stream": by_stream,
            "by_importance": by_importance,
            "zero_use_count": zero_use,
            "avg_use_count": round(avg_use, 2),
            "age_histogram": age_buckets,
            "contradiction_candidates": contradiction_count,
        }
    finally:
        conn.close()


def memory_scan(
    base_path: str | Path,
    *,
    category: str = "",
    importance_min: int = 0,
    importance_max: int = 5,
    use_count_min: int = 0,
    use_count_max: int | None = None,
    age_days_min: float = 0,
    age_days_max: float | None = None,
    stream: str = "",
    stale: bool = False,
    sort: str = "created_at_desc",
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """Paginated scan of memory entries with filters.

    Returns list of dicts with: id, source, text_preview (200 chars),
    tags, stream, topic, importance, category, use_count, age_days,
    facts_count, created_at.
    """
    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)
        now = time.time()

        conditions = ["stale = ?"]
        params: list = [1 if stale else 0]

        if category:
            conditions.append("category = ?")
            params.append(category)
        if importance_min > 0:
            conditions.append("importance >= ?")
            params.append(importance_min)
        if importance_max < 5:
            conditions.append("importance <= ?")
            params.append(importance_max)
        if use_count_min > 0:
            conditions.append("use_count >= ?")
            params.append(use_count_min)
        if use_count_max is not None:
            conditions.append("use_count <= ?")
            params.append(use_count_max)
        if age_days_min > 0:
            conditions.append("created_at <= ?")
            params.append(now - age_days_min * 86400)
        if age_days_max is not None:
            conditions.append("created_at >= ?")
            params.append(now - age_days_max * 86400)
        if stream:
            conditions.append("stream = ?")
            params.append(stream)

        where = " AND ".join(conditions)

        sort_map = {
            "created_at_desc": "created_at DESC",
            "created_at_asc": "created_at ASC",
            "importance_desc": "importance DESC",
            "importance_asc": "importance ASC",
            "use_count_desc": "use_count DESC",
            "use_count_asc": "use_count ASC",
        }
        order = sort_map.get(sort, "created_at DESC")

        rows = conn.execute(
            f"SELECT id, source, block_text, tags, stream, topic, "
            f"importance, category, use_count, created_at "
            f"FROM memory_entries WHERE {where} "
            f"ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()

        entry_ids = [r[0] for r in rows]
        facts_map = _get_facts_for_entries(conn, entry_ids)

        entries = []
        for r in rows:
            eid = r[0]
            age_days = (now - r[9]) / 86400
            entries.append({
                "id": eid,
                "source": r[1],
                "text_preview": r[2][:200] + ("..." if len(r[2]) > 200 else ""),
                "tags": r[3],
                "stream": r[4],
                "topic": r[5],
                "importance": r[6],
                "category": r[7],
                "use_count": r[8],
                "age_days": round(age_days, 1),
                "facts_count": len(facts_map.get(eid, [])),
                "created_at": datetime.fromtimestamp(r[9], tz=UTC).strftime("%Y-%m-%d %H:%M"),
            })
        return entries
    finally:
        conn.close()


def memory_find_duplicates(
    base_path: str | Path,
    threshold: float = 0.92,
    limit: int = 50,
) -> list[list[dict]]:
    """Find clusters of semantically similar entries via vector cosine similarity.

    Returns list of clusters, where each cluster is a list of entry dicts.
    Only entries with embeddings are considered.
    """
    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)
        if not _load_sqlite_vec(conn):
            return []

        rows = conn.execute(
            "SELECT me.id, me.block_text, me.importance, me.created_at, "
            "me.category, me.use_count, mv.embedding "
            "FROM memory_entries me "
            "JOIN memory_vec mv ON me.id = mv.id "
            "WHERE me.stale = 0 "
            "ORDER BY me.created_at DESC "
            "LIMIT 2000"
        ).fetchall()

        if len(rows) < 2:
            return []

        now = time.time()
        entries_by_id: dict[int, dict] = {}
        embeddings_by_id: dict[int, bytes] = {}

        for r in rows:
            eid = r[0]
            entries_by_id[eid] = {
                "id": eid,
                "text_preview": r[1][:200] + ("..." if len(r[1]) > 200 else ""),
                "importance": r[2] or 0,
                "age_days": round((now - r[3]) / 86400, 1),
                "category": r[4] or "",
                "use_count": r[5] or 0,
            }
            if r[6]:
                embeddings_by_id[eid] = r[6]

        clustered: set[int] = set()
        clusters: list[list[dict]] = []
        entry_ids = list(embeddings_by_id.keys())

        for eid in entry_ids:
            if eid in clustered:
                continue

            neighbors = conn.execute(
                "SELECT id, distance FROM memory_vec "
                "WHERE embedding MATCH ? AND k = 10",
                (embeddings_by_id[eid],),
            ).fetchall()

            cluster_ids = [eid]
            for nid, distance in neighbors:
                if nid == eid or nid in clustered:
                    continue
                # sqlite-vec distance is L2; convert to approximate cosine
                # For normalized vectors: cosine_sim ≈ 1 - distance²/2
                cosine_sim = max(0.0, 1.0 - (distance * distance) / 2)
                if cosine_sim >= threshold and nid in entries_by_id:
                    cluster_ids.append(nid)

            if len(cluster_ids) > 1:
                cluster = [entries_by_id[cid] for cid in cluster_ids if cid in entries_by_id]
                clusters.append(cluster)
                clustered.update(cluster_ids)

            if len(clusters) >= limit:
                break

        return clusters
    finally:
        conn.close()


def memory_find_contradictions(
    base_path: str | Path,
    limit: int = 50,
) -> list[dict]:
    """Find SPO triples where the same (S, P) has multiple distinct O values.

    Uses the normalized memory_facts table for efficient detection.
    """
    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)
        _ensure_facts_table(conn)
        _ensure_facts_backfill(conn)

        # Two-step: first find conflicting (S,P) pairs, then fetch details
        conflict_pairs = conn.execute(
            "SELECT subject, predicate "
            "FROM memory_facts "
            "WHERE valid_until IS NULL "
            "GROUP BY subject, predicate "
            "HAVING COUNT(DISTINCT object) > 1 "
            "LIMIT ?",
            (limit,),
        ).fetchall()

        results = []
        for subject, predicate in conflict_pairs:
            fact_rows = conn.execute(
                "SELECT DISTINCT object, entry_id, created_at "
                "FROM memory_facts "
                "WHERE subject = ? AND predicate = ? AND valid_until IS NULL "
                "ORDER BY created_at DESC",
                (subject, predicate),
            ).fetchall()

            seen_objects: set[str] = set()
            values = []
            all_entry_ids = []
            for obj, entry_id, created_at in fact_rows:
                all_entry_ids.append(entry_id)
                if obj not in seen_objects:
                    seen_objects.add(obj)
                    values.append({
                        "object": obj,
                        "entry_id": entry_id,
                        "created_at": datetime.fromtimestamp(created_at, tz=UTC).strftime("%Y-%m-%d"),
                    })
            results.append({
                "subject": subject,
                "predicate": predicate,
                "values": values,
                "entry_ids": list(set(all_entry_ids)),
            })
        return results
    finally:
        conn.close()


def memory_bulk_supersede(
    base_path: str | Path,
    entry_ids: list[int],
    reason: str = "",
) -> str:
    """Batch mark entries as superseded. Single transaction.

    Also invalidates corresponding facts in memory_facts.
    """
    if not entry_ids:
        return "No entries to supersede."
    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)
        now = time.time()
        placeholders = ",".join("?" * len(entry_ids))

        # Mark entries
        updated = conn.execute(
            f"UPDATE memory_entries SET valid_until = ?, stale = 1 "
            f"WHERE id IN ({placeholders}) AND stale = 0",
            [now, *entry_ids],
        ).rowcount

        # Remove from FTS
        conn.execute(
            f"DELETE FROM memory_fts WHERE block_hash IN ("
            f"  SELECT block_hash FROM memory_entries WHERE id IN ({placeholders})"
            f")",
            entry_ids,
        )

        # Invalidate facts
        _ensure_facts_table(conn)
        conn.execute(
            f"UPDATE memory_facts SET valid_until = ? "
            f"WHERE entry_id IN ({placeholders}) AND valid_until IS NULL",
            [now, *entry_ids],
        )

        conn.commit()
        reason_note = f" Reason: {reason}" if reason else ""
        return f"Superseded {updated}/{len(entry_ids)} entries.{reason_note}"
    finally:
        conn.close()


def memory_merge(
    base_path: str | Path,
    entry_ids: list[int],
    merged_text: str,
    *,
    facts: list[dict] | None = None,
    entities: list[str] | None = None,
    importance: int = 0,
    category: str = "",
    user_email: str = "",
) -> str:
    """Supersede N entries and create one consolidated replacement.

    Atomic: single transaction for supersede + insert.
    """
    if not entry_ids:
        return "No entries to merge."
    if not merged_text.strip():
        return "Error: merged_text cannot be empty."

    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)
        now = time.time()
        placeholders = ",".join("?" * len(entry_ids))

        # Supersede old entries
        conn.execute(
            f"UPDATE memory_entries SET valid_until = ?, stale = 1 "
            f"WHERE id IN ({placeholders}) AND stale = 0",
            [now, *entry_ids],
        )

        # Remove old from FTS
        conn.execute(
            f"DELETE FROM memory_fts WHERE block_hash IN ("
            f"  SELECT block_hash FROM memory_entries WHERE id IN ({placeholders})"
            f")",
            entry_ids,
        )

        # Invalidate old facts
        _ensure_facts_table(conn)
        conn.execute(
            f"UPDATE memory_facts SET valid_until = ? "
            f"WHERE entry_id IN ({placeholders}) AND valid_until IS NULL",
            [now, *entry_ids],
        )

        resolved_facts = facts if facts is not None else _extract_facts(merged_text)
        if resolved_facts:
            resolved_facts, _ = _validate_fact_predicates(resolved_facts)
        entities_str = "|".join(entities) if entities else ""
        source_ids = ",".join(str(i) for i in entry_ids)
        tags = f"#consolidated #source-ids:{source_ids}"

        if category and category not in VALID_CATEGORIES:
            category = ""
        if importance and (importance < 1 or importance > 5):
            importance = 0

        bhash = _block_hash(merged_text)
        cur = conn.execute(
            """INSERT OR IGNORE INTO memory_entries
               (source, block_text, block_hash, tags, stream, topic,
                user_email, created_at, last_used, use_count, stale,
                valid_from, valid_until, facts_json, embedding,
                importance, category, entities)
               VALUES ('consolidation', ?, ?, ?, '', '', ?, ?, NULL, 0, 0, ?, NULL, '', NULL, ?, ?, ?)""",
            (merged_text, bhash, tags, user_email, now, now,
             importance, category, entities_str),
        )
        if cur.rowcount == 0:
            # Hash collision — roll back supersede by unsetting stale
            conn.execute(
                f"UPDATE memory_entries SET valid_until = NULL, stale = 0 "
                f"WHERE id IN ({placeholders}) AND stale = 1 AND valid_until = ?",
                [*entry_ids, now],
            )
            conn.execute(
                f"UPDATE memory_facts SET valid_until = NULL "
                f"WHERE entry_id IN ({placeholders}) AND valid_until = ?",
                [*entry_ids, now],
            )
            conn.commit()
            return (
                "Error: merged text has same hash as existing entry. "
                "No entries were modified."
            )
        new_id = cur.lastrowid
        # Sync facts to normalized table before final commit
        if resolved_facts and new_id:
            _sync_facts_to_table(conn, new_id, resolved_facts, now)
        conn.commit()

        # Index in FTS
        if new_id:
            try:
                _index_block(base, "consolidation", merged_text)
            except Exception:
                logger.debug("FTS index failed after merge", exc_info=True)

            # Async embedding
            threading.Thread(
                target=_embed_and_store,
                args=(base, new_id, merged_text),
                daemon=True,
                name=f"memory-embed-merge-{new_id}",
            ).start()

        return (
            f"Merged {len(entry_ids)} entries into #{new_id}. "
            f"Superseded: {','.join(str(i) for i in entry_ids)}"
        )
    finally:
        conn.close()


def memory_update_entry(
    base_path: str | Path,
    entry_id: int,
    *,
    importance: int | None = None,
    category: str | None = None,
    entities: str | None = None,
    facts: list[dict] | None = None,
) -> str:
    """Patch metadata on an existing entry without rewriting block_text.

    Only updates non-None fields. Facts are written to memory_facts only.
    """
    base = Path(base_path)
    conn = _get_db_conn(base)
    try:
        _ensure_entries_table(conn)

        row = conn.execute(
            "SELECT block_text, stale FROM memory_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if row is None:
            return f"Error: entry #{entry_id} not found."
        if row[1]:
            return f"Error: entry #{entry_id} is superseded."

        updates: list[str] = []
        params: list = []

        if importance is not None:
            if importance < 0 or importance > 5:
                return f"Error: importance must be 0-5, got {importance}."
            updates.append("importance = ?")
            params.append(importance)
        if category is not None:
            if category and category not in VALID_CATEGORIES:
                return f"Error: invalid category '{category}'."
            updates.append("category = ?")
            params.append(category)
        if entities is not None:
            updates.append("entities = ?")
            params.append(entities)

        if updates:
            params.append(entry_id)
            conn.execute(
                f"UPDATE memory_entries SET {', '.join(updates)} WHERE id = ?",
                params,
            )

        changed = [u.split(" = ")[0] for u in updates]

        if facts is not None:
            if facts:
                facts, _ = _validate_fact_predicates(facts)
            _ensure_facts_table(conn)
            conn.execute(
                "DELETE FROM memory_facts WHERE entry_id = ? AND valid_until IS NULL",
                (entry_id,),
            )
            if facts:
                created_at = conn.execute(
                    "SELECT created_at FROM memory_entries WHERE id = ?",
                    (entry_id,),
                ).fetchone()[0]
                _sync_facts_to_table(conn, entry_id, facts, created_at)
            changed.append("facts")

        if not changed:
            return "No fields to update."

        conn.commit()
        return f"Updated entry #{entry_id}: {', '.join(changed)}"
    finally:
        conn.close()


if __name__ == "__main__":
    import argparse

    from lib.config import PROJECT_ROOT

    parser = argparse.ArgumentParser(description="Memory system CLI")
    sub = parser.add_subparsers(dest="command")

    bp = sub.add_parser("backfill", help="Ingest markdown files into SQLite")
    bp.add_argument("--embeddings", action="store_true", help="Also backfill embeddings")
    bp.add_argument("--force", action="store_true",
                    help="Delete existing entries and re-import from markdown")
    bp.add_argument("--db", type=str, default="", help="Base data directory (default: data/)")

    args = parser.parse_args()
    if args.command == "backfill":
        import logging
        logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

        base = Path(args.db) if args.db else PROJECT_ROOT / "data"

        conn = _get_db_conn(base)
        try:
            _ensure_entries_table(conn)
            count = conn.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
            print(f"Existing entries: {count}")
        finally:
            conn.close()

        if args.force and count > 0:
            print(f"WARNING: Deleting {count} existing entries for re-import")
            conn = _get_db_conn(base)
            try:
                conn.execute("DELETE FROM memory_entries")
                conn.execute("DELETE FROM memory_fts")
                conn.commit()
                print("Cleared existing entries")
            finally:
                conn.close()

        inserted = _backfill_entries(base)
        print(f"Backfilled {inserted} entries from markdown files")

        if args.embeddings:
            print("Backfilling embeddings...")
            _backfill_embeddings(base)
            print("Embedding backfill complete")
    else:
        parser.print_help()
