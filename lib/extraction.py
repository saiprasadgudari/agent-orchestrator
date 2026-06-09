"""LLM-based metadata extraction for memory entries.

One-time backfill tool using Claude Sonnet 4.6 to extract structured metadata
from historical memory entries that were written before structured fields existed.

Going forward, agents provide facts/entities/importance/category inline when
calling memory_write — no separate extraction step needed.

Extracts:
- facts: subject-predicate-object triples
- entities: named entities (people, tools, systems, projects)
- importance: 1-5 scale
- category: fact | episode | preference | procedure | reference | person | organization | concept | goal | location
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

from lib.memory import CANONICAL_PREDICATES, VALID_CATEGORIES

logger = logging.getLogger(__name__)

_EXTRACTION_MODEL = "claude-sonnet-4-6"

def _get_system_prompt() -> str:
    pred_list = ", ".join(sorted(CANONICAL_PREDICATES))
    cat_list = ", ".join(sorted(VALID_CATEGORIES))
    return f"""\
You extract structured metadata from memory entries written by an AI assistant.

Return ONLY a JSON object with these fields:

{{
  "facts": [{{"s": "subject", "p": "predicate", "o": "object"}}, ...],
  "entities": ["entity1", "entity2", ...],
  "importance": <1-5>,
  "category": "<one of: {cat_list}>"
}}

Rules:
- facts: Extract real knowledge triples. You MUST use ONLY these canonical predicates: {pred_list}. Do NOT invent new predicates — pick the closest canonical one. Keep subjects and objects short (1-4 words each). Only extract facts clearly stated in the text. Prefer specific over generic.
- entities: Named entities only — people names, tool/service names, project names, team names, infrastructure names. Not generic nouns like "database" or "server" unless they're a specific named thing.
- importance: 1=trivial/transient, 2=minor context, 3=useful reference, 4=important operational knowledge, 5=critical/must-not-forget
- category: "fact" for stable truths (X uses Y, X is at location Z), "episode" for events/incidents/debugging sessions, "preference" for someone's preference or communication style, "procedure" for how-to/runbook/workflow steps, "reference" for pointers to external resources/URLs/docs, "person" for info about a person, "organization" for org info, "concept" for conceptual knowledge, "goal" for objectives/targets, "location" for geographic/path info

If there are no extractable facts, return an empty facts array.
Keep entity names as they appear in the text (don't normalize case)."""


def _get_anthropic_client(api_key: str | None = None):
    """Create Anthropic client."""
    key = api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    try:
        import anthropic
        return anthropic.Anthropic(api_key=key, timeout=30.0)
    except Exception:
        logger.debug("Failed to initialize Anthropic client", exc_info=True)
        return None


def extract_metadata(text: str, client=None) -> dict | None:
    """Extract structured metadata from a single memory entry.

    Returns dict with keys: facts, entities, importance, category.
    Returns None on failure.
    """
    if client is None:
        client = _get_anthropic_client()
    if client is None:
        return None

    # Truncate very long entries to save tokens
    truncated = text[:4000] if len(text) > 4000 else text

    try:
        resp = client.messages.create(
            model=_EXTRACTION_MODEL,
            system=_get_system_prompt(),
            messages=[
                {"role": "user", "content": f"Extract metadata from this memory entry:\n\n{truncated}"},
            ],
            temperature=0,
            max_tokens=1024,
        )
        raw = resp.content[0].text

        # Strip markdown code fences if present
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
            if raw.rstrip().endswith("```"):
                raw = raw.rstrip()[:-3]

        # Fix common malformation: {"s": "X", "pred", "o": "Y"} → {"s": "X", "p": "pred", "o": "Y"}
        raw = re.sub(
            r'"s":\s*"([^"]*)",\s*"([a-z_]+)",\s*"o":',
            r'"s": "\1", "p": "\2", "o":',
            raw,
        )

        # Handle truncated JSON (output hit max_tokens mid-object)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            # Try to salvage by closing open structures
            salvaged = raw.rstrip().rstrip(",")
            # Close any open string
            if salvaged.count('"') % 2 == 1:
                salvaged += '"'
            # Close open arrays/objects
            for ch in ("]", "}", "]", "}"):
                try:
                    json.loads(salvaged)
                    break
                except json.JSONDecodeError:
                    salvaged += ch
            parsed = json.loads(salvaged)

        # Validate structure
        facts = parsed.get("facts", [])
        if not isinstance(facts, list):
            facts = []
        facts = [f for f in facts if isinstance(f, dict) and "s" in f and "p" in f and "o" in f]

        entities = parsed.get("entities", [])
        if not isinstance(entities, list):
            entities = []
        entities = [e for e in entities if isinstance(e, str) and e.strip()]

        importance = parsed.get("importance", 0)
        if not isinstance(importance, int) or importance < 1 or importance > 5:
            importance = 0

        category = parsed.get("category", "")
        if category not in VALID_CATEGORIES:
            category = ""

        return {
            "facts": facts,
            "entities": entities,
            "importance": importance,
            "category": category,
        }
    except Exception:
        logger.debug("extract_metadata failed", exc_info=True)
        return None


def extract_and_update(
    db_path: Path,
    entry_id: int,
    block_text: str,
    client=None,
) -> bool:
    """Extract metadata for one entry and update the DB. Returns success."""
    result = extract_metadata(block_text, client=client)
    if result is None:
        return False

    entities_str = "|".join(result["entities"])

    try:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                """UPDATE memory_entries
                   SET entities = ?, importance = ?, category = ?
                   WHERE id = ?""",
                (entities_str, result["importance"], result["category"], entry_id),
            )

            if result["facts"]:
                from lib.memory import (
                    _ensure_facts_table,
                    _sync_facts_to_table,
                    _validate_fact_predicates,
                )
                facts, _ = _validate_fact_predicates(result["facts"])
                _ensure_facts_table(conn)
                conn.execute(
                    "DELETE FROM memory_facts WHERE entry_id = ? AND valid_until IS NULL",
                    (entry_id,),
                )
                created_at = conn.execute(
                    "SELECT created_at FROM memory_entries WHERE id = ?",
                    (entry_id,),
                ).fetchone()[0]
                _sync_facts_to_table(conn, entry_id, facts, created_at)

            conn.commit()
            return True
        finally:
            conn.close()
    except Exception:
        logger.debug("Failed to update entry %d", entry_id, exc_info=True)
        return False


def backfill_extraction(
    db_path: Path,
    *,
    api_key: str | None = None,
    max_entries: int = 0,
    concurrency: int = 8,
    force: bool = False,
    retries: int = 2,
    progress_callback=None,
) -> dict:
    """Batch backfill LLM extraction for entries missing metadata.

    Uses a ThreadPoolExecutor instead of spawning thousands of threads.

    Args:
        db_path: Path to memory_index.db
        api_key: Anthropic API key (or reads from ANTHROPIC_API_KEY env)
        max_entries: Max entries to process (0 = all)
        concurrency: Number of parallel extraction workers
        force: If True, re-extract even for entries that already have metadata
        retries: Number of retries on failure per entry
        progress_callback: Optional callable(processed, total, successes, failures)

    Returns:
        dict with keys: processed, successes, failures, total_needing_extraction
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    client = _get_anthropic_client(api_key)
    if client is None:
        return {"error": "No Anthropic API key", "processed": 0, "successes": 0, "failures": 0}

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")

    # Find entries needing extraction
    if force:
        where = "1=1"
    else:
        where = "(importance = 0 OR importance IS NULL) AND (category = '' OR category IS NULL)"

    query = f"""SELECT id, block_text FROM memory_entries
            WHERE {where}
            ORDER BY created_at DESC"""
    params: list = []
    if max_entries > 0:
        query += " LIMIT ?"
        params.append(max_entries)
    rows = conn.execute(query, params).fetchall()
    conn.close()

    total = len(rows)
    if total == 0:
        return {"processed": 0, "successes": 0, "failures": 0, "total_needing_extraction": 0}

    successes = 0
    failures = 0
    processed = 0
    lock = threading.Lock()

    def process_one(entry_id: int, text: str) -> bool:
        for attempt in range(1 + retries):
            if extract_and_update(db_path, entry_id, text, client=client):
                return True
            if attempt < retries:
                time.sleep(1 * (attempt + 1))  # backoff: 1s, 2s
        return False

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {
            pool.submit(process_one, entry_id, text): entry_id
            for entry_id, text in rows
        }
        for future in as_completed(futures):
            ok = future.result()
            with lock:
                if ok:
                    successes += 1
                else:
                    failures += 1
                processed += 1
                if progress_callback:
                    progress_callback(processed, total, successes, failures)

    return {
        "processed": processed,
        "successes": successes,
        "failures": failures,
        "total_needing_extraction": total,
    }


if __name__ == "__main__":
    import argparse

    from lib.config import PROJECT_ROOT

    parser = argparse.ArgumentParser(
        description="Backfill LLM-based metadata extraction for memory entries."
    )
    parser.add_argument("--force", action="store_true",
                        help="Re-extract even for entries that already have metadata")
    parser.add_argument("--max", type=int, default=0, dest="max_entries",
                        help="Max entries to process (0 = all)")
    parser.add_argument("--concurrency", type=int, default=8,
                        help="Number of parallel extraction workers")
    parser.add_argument("--db", type=str, default="",
                        help="Path to memory_index.db (default: data/memory_index.db)")
    args = parser.parse_args()

    db = Path(args.db) if args.db else PROJECT_ROOT / "data" / "memory_index.db"
    if not db.exists():
        print(f"Database not found: {db}")
        raise SystemExit(1)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    def progress(done, total, ok, fail):
        print(f"\r  {done}/{total} ({ok} ok, {fail} fail)", end="", flush=True)

    print(f"Backfilling extraction from {db} (force={args.force}, max={args.max_entries or 'all'})")
    result = backfill_extraction(
        db,
        max_entries=args.max_entries,
        concurrency=args.concurrency,
        force=args.force,
        progress_callback=progress,
    )
    print()  # newline after progress
    print(f"Done: {result}")
