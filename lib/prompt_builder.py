"""Prompt-building helpers extracted from the listener.

Pure functions for fetching and injecting the context index and
auto-recalled memory into session system prompts.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import requests

from lib.config import PROJECT_ROOT

logger = logging.getLogger(__name__)


def fetch_context_index(logger, index_url: str = "", memory_path: Path | None = None) -> str | None:
    """Fetch the context index for injection into session system prompts.

    Tries the live endpoint first (2s connect / 5s read timeout).
    On success, atomically updates the disk cache via tmp+rename.
    On failure, falls back to the cached copy. Returns None if both
    fail (cold start with no network).

    Args:
        index_url: URL to fetch. Empty = skip fetch, use cache only.
        memory_path: Directory for cache file. Defaults to PROJECT_ROOT/data.
    """
    cache_path = (memory_path or PROJECT_ROOT / "data") / "the_index.md"

    if index_url:
        try:
            resp = requests.get(index_url, timeout=(2, 5))
            resp.raise_for_status()
            content = resp.text.strip()
            if content:
                # Atomic write: tmp file + os.replace() (safe under concurrent spawns)
                tmp_path = cache_path.with_suffix(".tmp")
                tmp_path.write_text(content)
                os.replace(tmp_path, cache_path)
                return content
        except Exception:
            logger.debug("Index fetch failed, falling back to cache", exc_info=True)

    # Disk fallback (also used when index_url is empty)
    try:
        if cache_path.exists():
            return cache_path.read_text().strip() or None
    except OSError:
        pass
    return None


def inject_context_index(prompt: str, index_content: str) -> str:
    """Replace the {the_index} placeholder with live context-index content.

    The template keeps its surrounding heading; this method
    only replaces the ``{the_index}`` token with wrapped content.
    """
    wrapped = (
        "<the_index>\n"
        f"{index_content}\n"
        "</the_index>"
    )
    return prompt.replace("{the_index}", wrapped)


# ── Memory injection ────────────────────────────────────────────────


def retrieve_and_format_memory(
    memory_path: Path,
    stream: str = "",
    topic: str = "",
    user_email: str = "",
    prompt_override: str = "",
    threshold: float = 0.3,
    max_entries: int = 8,
) -> str:
    """Retrieve relevant memory entries for session injection.

    Tiered injection format:
      1. **Key Facts** — relevant SPO triples from the knowledge graph
      2. **Recent Context** — full entries from requester + hybrid search
      3. **Manifest** — summary of available deeper memory (topic counts)

    Returns a formatted string ready for ``format_memory_block()`` /
    ``inject_memory()``, or an empty string on failure or when nothing matches.

    Hard timeout: if the whole thing takes >3s, return whatever is available.
    """
    try:
        start = time.monotonic()
        deadline = start + 3.0
        db_path = memory_path / "memory_index.db"
        if not db_path.exists():
            return ""

        # Per-pass time budgets (within the 3s global deadline)
        # Pass 1 (requester context): ~0.5s budget, no embedding, no explicit deadline
        pass2_deadline = start + 2.5   # 2.0s for hybrid search (may embed)
        # pass3 gets whatever remains before the 3s deadline

        # Build context query from session metadata
        query_parts: list[str] = []
        if stream and not stream.startswith("__"):
            query_parts.append(stream)
        if topic:
            query_parts.append(topic)
        if prompt_override:
            query_parts.append(prompt_override[:200])
        context_query = " ".join(query_parts).strip()
        if not context_query and not user_email:
            return ""

        seen_hashes: set[str] = set()
        # Entries now carry full metadata for tiered formatting
        entries: list[dict] = []
        now = time.time()

        from lib.memory import _block_hash

        # ── Pass 1: Requester's recent entries + entries about requester ──
        if user_email:
            try:
                conn = sqlite3.connect(str(db_path), timeout=1)
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    rows = conn.execute(
                        """SELECT id, source, block_text, created_at,
                                  entities, importance, category, use_count
                           FROM memory_entries
                           WHERE user_email = ?
                             AND stale = 0
                             AND (valid_until IS NULL OR valid_until > ?)
                           ORDER BY created_at DESC
                           LIMIT 3""",
                        (user_email, now),
                    ).fetchall()
                    user_name = user_email.split("@")[0].lower() if "@" in user_email else ""
                    if user_name and len(user_name) > 1:
                        about_rows = conn.execute(
                            """SELECT id, source, block_text, created_at,
                                      entities, importance, category, use_count
                               FROM memory_entries
                               WHERE LOWER(entities) LIKE ?
                                 AND stale = 0
                                 AND (valid_until IS NULL OR valid_until > ?)
                               ORDER BY importance DESC, created_at DESC
                               LIMIT 3""",
                            (f"%{user_name}%", now),
                        ).fetchall()
                        rows = list(rows) + list(about_rows)
                    for eid, source, block_text, created_at, entities, importance, category, use_count in rows:
                        bhash = _block_hash(block_text)
                        if bhash not in seen_hashes:
                            seen_hashes.add(bhash)
                            entries.append({
                                "entry_id": eid,
                                "date": datetime.fromtimestamp(created_at, tz=UTC).strftime("%Y-%m-%d"),
                                "source": source,
                                "text": block_text,
                                "entities": entities or "",
                                "importance": importance or 0,
                                "category": category or "",
                                "use_count": use_count or 0,
                            })
                finally:
                    conn.close()
            except Exception:
                logger.debug("Memory requester-context pass failed", exc_info=True)

        # ── Pass 2: Relevance match (hybrid search) ────────────
        if context_query and time.monotonic() < pass2_deadline:
            remaining_slots = max_entries - len(entries)
            if remaining_slots > 0:
                # Collect block_texts from search results, then batch-fetch metadata
                search_results: list[tuple[str, str]] = []  # (source, block_text)
                try:
                    from lib.memory import _hybrid_search

                    hybrid_results = _hybrid_search(
                        memory_path,
                        context_query,
                        limit=remaining_slots,
                        threshold=threshold,
                    )
                    for _eid, source, block_text, _score in hybrid_results:
                        bhash = _block_hash(block_text)
                        if bhash not in seen_hashes:
                            seen_hashes.add(bhash)
                            search_results.append((source, block_text))
                except Exception:
                    logger.debug("Memory relevance pass failed", exc_info=True)
                    if time.monotonic() < deadline:
                        try:
                            from lib.memory import _memory_search_fts

                            fts_results = _memory_search_fts(
                                memory_path, context_query, remaining_slots
                            )
                            for source, block_text in fts_results:
                                bhash = _block_hash(block_text)
                                if bhash not in seen_hashes:
                                    seen_hashes.add(bhash)
                                    search_results.append((source, block_text))
                        except Exception:
                            logger.debug("Memory FTS5 fallback also failed", exc_info=True)

                # Batch metadata fetch — single DB connection for all results
                if search_results:
                    meta_map = _batch_entry_metadata(db_path, [bt for _, bt in search_results])
                    for source, block_text in search_results:
                        bhash = _block_hash(block_text)
                        meta = meta_map.get(bhash, {})
                        entries.append({
                            "entry_id": meta.get("id"),
                            "date": meta.get("date", "unknown"),
                            "source": source,
                            "text": block_text,
                            "entities": meta.get("entities", ""),
                            "importance": meta.get("importance", 0),
                            "category": meta.get("category", ""),
                            "use_count": meta.get("use_count", 0),
                        })

        # ── Pass 3: Stream metadata fallback ──────────────────
        remaining_slots = max_entries - len(entries)
        if remaining_slots > 0 and stream and not stream.startswith("__") and time.monotonic() < deadline:
            try:
                conn = sqlite3.connect(str(db_path), timeout=1)
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    rows = conn.execute(
                        """SELECT id, source, block_text, created_at,
                                  entities, importance, category, use_count
                           FROM memory_entries
                           WHERE stream = ?
                             AND stale = 0
                             AND (valid_until IS NULL OR valid_until > ?)
                           ORDER BY use_count DESC, created_at DESC
                           LIMIT ?""",
                        (stream, now, remaining_slots),
                    ).fetchall()
                    for eid, source, block_text, created_at, entities, importance, category, use_count in rows:
                        bhash = _block_hash(block_text)
                        if bhash not in seen_hashes:
                            seen_hashes.add(bhash)
                            entries.append({
                                "entry_id": eid,
                                "date": datetime.fromtimestamp(created_at, tz=UTC).strftime("%Y-%m-%d"),
                                "source": source,
                                "text": block_text,
                                "entities": entities or "",
                                "importance": importance or 0,
                                "category": category or "",
                                "use_count": use_count or 0,
                            })
                finally:
                    conn.close()
            except Exception:
                logger.debug("Memory stream-metadata fallback failed", exc_info=True)

        if not entries:
            return ""

        entries = entries[:max_entries]

        # ── Format: Tiered injection ──────────────────────────

        sections: list[str] = []

        # Batch-fetch facts from memory_facts for all entries
        entry_ids = [e["entry_id"] for e in entries if e.get("entry_id")]
        facts_map: dict[int, list[dict]] = {}
        if entry_ids:
            try:
                from lib.memory import _ensure_entries_table, _get_db_conn, _get_facts_for_entries
                fact_conn = _get_db_conn(memory_path)
                try:
                    _ensure_entries_table(fact_conn)
                    facts_map = _get_facts_for_entries(fact_conn, entry_ids)
                finally:
                    fact_conn.close()
            except Exception:
                logger.debug("Batch facts fetch failed", exc_info=True)

        # Tier 1: Key Facts — SPO triples from memory_facts
        all_facts: list[str] = []
        for e in entries:
            eid = e.get("entry_id")
            entry_facts = facts_map.get(eid, []) if eid else []
            for f in entry_facts:
                s, p, o = f.get("s", ""), f.get("p", ""), f.get("o", "")
                if s and p and o:
                    fact_line = f"- {s} -> {p} -> {o}"
                    if fact_line not in all_facts:
                        all_facts.append(fact_line)
        if all_facts:
            # Cap at 30 facts to stay within token budget
            sections.append("## Key Facts\n" + "\n".join(all_facts[:30]))

        # Tier 2: Recent Context — full entries with metadata
        context_lines: list[str] = []
        for e in entries:
            text = e["text"].replace("\n", " ").strip()
            if len(text) > 500:
                text = text[:497] + "..."
            meta_parts = []
            if e["category"]:
                meta_parts.append(e["category"])
            if e["importance"]:
                meta_parts.append(f"imp={e['importance']}")
            meta_str = f" ({', '.join(meta_parts)})" if meta_parts else ""
            context_lines.append(f"[{e['date']}]{meta_str} {text}")
        sections.append("## Recent Context\n" + "\n".join(context_lines))

        # Tier 3: Manifest — what else is available (entity/stream counts)
        if time.monotonic() < deadline:
            manifest = _build_manifest(db_path, entries, stream, now)
            if manifest:
                sections.append("## Deeper Memory Available\n" + manifest)

        return "\n\n".join(sections)

    except Exception:
        logger.debug("retrieve_and_format_memory failed", exc_info=True)
        return ""


def _build_manifest(
    db_path: Path,
    already_loaded: list[dict],
    stream: str,
    now: float,
) -> str:
    """Build a compact manifest of available memory the agent can search for."""
    try:
        conn = sqlite3.connect(str(db_path), timeout=1)
        try:
            conn.execute("PRAGMA journal_mode=WAL")

            # Count entries by stream (top 5 streams with most entries)
            rows = conn.execute(
                """SELECT stream, COUNT(*) as cnt
                   FROM memory_entries
                   WHERE stale = 0 AND stream != ''
                     AND (valid_until IS NULL OR valid_until > ?)
                   GROUP BY stream
                   ORDER BY cnt DESC
                   LIMIT 8""",
                (now,),
            ).fetchall()

            lines: list[str] = []
            for s, cnt in rows:
                lines.append(f"- {cnt} entries in #{s}")

            # Count total
            total = conn.execute(
                "SELECT COUNT(*) FROM memory_entries WHERE stale = 0"
            ).fetchone()[0]

            # Count by category
            cat_rows = conn.execute(
                """SELECT category, COUNT(*) FROM memory_entries
                   WHERE stale = 0 AND category != ''
                   GROUP BY category ORDER BY COUNT(*) DESC"""
            ).fetchall()
            if cat_rows:
                cat_parts = [f"{cnt} {cat}" for cat, cnt in cat_rows[:6]]
                lines.append(f"- By type: {', '.join(cat_parts)}")

            lines.append(f"- {total} total entries — use memory_search() to retrieve")

            return "\n".join(lines)
        finally:
            conn.close()
    except Exception:
        logger.debug("_build_manifest failed", exc_info=True)
        return ""


def _batch_entry_metadata(db_path: Path, block_texts: list[str]) -> dict[str, dict]:
    """Batch-fetch metadata for multiple block_text entries in a single query.

    Returns {block_hash: {id, date, entities, importance, category, use_count}}.
    """
    if not block_texts:
        return {}
    result: dict[str, dict] = {}
    try:
        from lib.memory import _block_hash
        hashes = [_block_hash(bt) for bt in block_texts]
        conn = sqlite3.connect(str(db_path), timeout=1)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            placeholders = ",".join("?" * len(hashes))
            rows = conn.execute(
                f"""SELECT id, block_hash, created_at, entities,
                           importance, category, use_count
                    FROM memory_entries WHERE block_hash IN ({placeholders})""",
                hashes,
            ).fetchall()
            for row in rows:
                bhash = row[1]
                date_str = "unknown"
                if row[2]:
                    date_str = datetime.fromtimestamp(
                        row[2], tz=UTC
                    ).strftime("%Y-%m-%d")
                result[bhash] = {
                    "id": row[0],
                    "date": date_str,
                    "entities": row[3] or "",
                    "importance": row[4] or 0,
                    "category": row[5] or "",
                    "use_count": row[6] or 0,
                }
        finally:
            conn.close()
    except Exception:
        logger.debug("_batch_entry_metadata failed", exc_info=True)
    return result


def format_memory_block(memory_content: str) -> str:
    """Wrap auto-recalled memory content in a self-explaining <agent_memory> block.

    Designed to stand alone in the initial user turn (not the system prompt).
    The preamble makes the block's role legible without relying on any
    external context — it describes what the block is, how to treat it, and
    how it ranks against the active conversation.
    """
    return (
        "<agent_memory>\n"
        "Auto-recalled context from past sessions — treat as LEADS, not ground truth. "
        "The current conversation (below this block) supersedes any memory entry here. "
        "Before asserting a fact pulled from this block, verify it via tool call "
        "(code read, chat search, live system query). "
        "Source hierarchy: current code > chat history > memory. "
        "Call memory_search() for deeper recall beyond the entries shown.\n\n"
        f"{memory_content}\n"
        "</agent_memory>"
    )


def inject_memory(prompt: str, memory_content: str) -> str:
    """Back-compat wrapper: inject an <agent_memory> block into a prompt string.

    Historical call site inserted before ``## Session Identity`` in the system
    prompt. New call site prepends to the initial user turn via
    :func:`format_memory_block` directly. Kept for any remaining system-prompt
    callers and tests.
    """
    block = "\n\n" + format_memory_block(memory_content) + "\n"
    marker = "\n\n## Session Identity"
    if marker in prompt:
        return prompt.replace(marker, block + marker, 1)
    return prompt + block
