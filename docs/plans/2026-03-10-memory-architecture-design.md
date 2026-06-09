# Memory Architecture Design

Status: implemented. This document describes the design of Maestro's memory
subsystem and the reasoning behind the major choices. It is written to match
the code in `lib/memory.py`, `lib/embeddings.py`, and `lib/prompt_builder.py`.

## Goals

Maestro spawns a fresh, sandboxed agent session for each mention. Sessions are
deliberately isolated: each gets its own ephemeral workspace and is torn down on
exit. That isolation is good for safety and reproducibility, but it means an
agent starts every conversation with no memory of what previous sessions learned.

The memory subsystem is the cross-session knowledge store that fixes this. Its
goals are:

1. **Durable recall.** Knowledge written by one session is retrievable by any
   later session, indefinitely, without an arbitrary retention window.
2. **Semantic retrieval.** A query about "database migration" should surface an
   entry that says "agreed to use Postgres," even with no shared keywords.
3. **Automatic recall.** Relevant context should be surfaced to a session at
   startup without the agent having to remember to go looking for it.
4. **Knowledge that improves over time.** Contradictions should be detectable,
   stale entries should fade in ranking and be supersedable, and the store
   should get wiser rather than just larger.
5. **Zero new infrastructure.** Everything else in the system is SQLite files on
   local disk. Memory should follow the same operational model — no extra
   services to run, deploy, or monitor.

## Non-goals

- **Within-session state.** Memory is a between-session store. Two concurrent
  sessions cannot share discoveries in real time; reconciliation happens through
  the store, asynchronously. This is by design — sessions are isolated.
- **Replacing source systems.** The store contains what sessions choose to write
  to it. It is a curated knowledge layer, not a mirror of chat history, code, or
  external systems. Retrieved entries are treated as leads, not ground truth.

## Overview

The subsystem is a single SQLite database (`memory_index.db`) combining three
retrieval mechanisms over one shared set of entries:

- **FTS5** — full-text keyword search with BM25 ranking.
- **Vector search** — semantic similarity over embeddings via the `sqlite-vec`
  extension.
- **Knowledge graph** — a normalized table of subject–predicate–object (SPO)
  triples for entity-centric and relationship queries, plus contradiction
  detection.

Writes are DB-only. FTS5 and vector indexes are derived from the canonical
`memory_entries` table. A hybrid retriever fuses FTS5 and vector results with
Reciprocal Rank Fusion, then applies a composite score that blends relevance,
recency, frequency of use, agent-assigned importance, and content density.

```
┌──────────────────────────────────────────────────────────────────┐
│                        memory_index.db                              │
│                                                                     │
│  memory_entries  ──── canonical store (text + metadata + vector)    │
│        │                                                            │
│        ├──► memory_fts   (FTS5 virtual table, keyword search)       │
│        ├──► memory_vec   (sqlite-vec virtual table, ANN search)     │
│        └──► memory_facts (normalized SPO triples, knowledge graph)  │
└──────────────────────────────────────────────────────────────────┘
```

## Storage schema

All tables live in one database so joins and incremental index updates stay
simple and transactional.

### `memory_entries` — canonical store

```sql
CREATE TABLE memory_entries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,        -- "memory", "topic/<name>", "consolidation"
    block_text  TEXT NOT NULL,        -- the content
    block_hash  TEXT NOT NULL UNIQUE, -- SHA-256 prefix, dedup key
    tags        TEXT DEFAULT '',
    stream      TEXT DEFAULT '',      -- originating channel
    topic       TEXT DEFAULT '',      -- originating thread
    user_email  TEXT DEFAULT '',      -- who triggered the write
    created_at  REAL NOT NULL,
    last_used   REAL,                 -- last retrieval time (reinforcement)
    use_count   INTEGER DEFAULT 0,    -- reinforcement counter
    stale       INTEGER DEFAULT 0,    -- superseded flag
    valid_from  REAL,
    valid_until REAL,                 -- set when superseded (bitemporal)
    facts_json  TEXT DEFAULT '',      -- legacy fact blob (migrated to memory_facts)
    embedding   BLOB,                 -- packed float32 vector
    importance  INTEGER DEFAULT 0,    -- 1-5 agent-assigned, 0 = unset
    category    TEXT DEFAULT '',      -- controlled vocabulary (see below)
    entities    TEXT DEFAULT ''       -- pipe-delimited named entities
);
```

The `block_hash` (a 32-char SHA-256 prefix of the text) is the deduplication
key: inserts use `INSERT OR IGNORE`, so writing identical content twice is a
no-op. Indexes exist on `user_email`, `created_at`, `stream`, `category`, and
the `(stale, valid_until)` pair used by every retrieval filter.

Supersession is bitemporal rather than destructive: an entry is never deleted.
Marking it stale sets `stale = 1` and `valid_until = now()`, removes it from
FTS5, and invalidates its facts. History remains auditable.

### `memory_fts` — keyword index

```sql
CREATE VIRTUAL TABLE memory_fts USING fts5(
    source, block_text, block_hash UNINDEXED
);
```

Rebuilt from `memory_entries WHERE stale = 0` on first use, then updated
incrementally (one `INSERT` per write) so indexing stays O(1) on the hot path.
The `block_hash` column joins FTS rows back to their canonical entry. Queries
are sanitized — each token is quoted so FTS5 operators (`-`, `:`, `.`) are
treated as literals rather than syntax.

### `memory_vec` — vector index

```sql
CREATE VIRTUAL TABLE memory_vec USING vec0(
    id INTEGER PRIMARY KEY,
    embedding float[3072]
);
```

A `sqlite-vec` virtual table providing K-nearest-neighbor search. The dimension
matches the embedding model (see below). If `sqlite-vec` cannot be loaded, vector
search is disabled and the system runs FTS5-only — a clean degradation path with
no code changes required.

### `memory_facts` — knowledge graph

```sql
CREATE TABLE memory_facts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id    INTEGER NOT NULL,     -- provenance: which entry this came from
    subject     TEXT NOT NULL,
    predicate   TEXT NOT NULL,        -- canonicalized (see taxonomy)
    object      TEXT NOT NULL,
    created_at  REAL NOT NULL,
    valid_until REAL,                 -- NULL = currently active
    UNIQUE(entry_id, subject, predicate, object)
);
```

The normalized triple store is the source of truth for facts. Every triple keeps
a pointer to the entry it was extracted from, so the provenance chain is always
auditable. Triples are invalidated (`valid_until` set) when their parent entry is
superseded, never deleted.

## Embeddings

Embeddings are generated by an embedding model accessed over an HTTP API
(`lib/embeddings.py`), producing 3072-dimensional vectors. The module:

- Lazily initializes a client from an API key read from the environment, never
  from a config file.
- Caches recent embeddings in-process (bounded LRU) to avoid re-embedding
  identical text.
- Supports batch embedding for backfill, chunking large batches to stay within
  the provider's per-request limits.
- **Degrades gracefully.** If the API key is absent or a call fails, it returns
  `None` rather than raising. The memory system then falls back to FTS5.

Vectors are packed as float32 with `struct` and stored both as a BLOB on the
entry (durable, survives index rebuilds) and in the `memory_vec` virtual table
(queryable).

Embedding is **never on the synchronous write path.** A write returns as soon as
the row is inserted and the FTS index is updated; the embedding is computed on a
daemon thread and written back when ready. Entries that lack an embedding are
still fully searchable via FTS5 in the meantime, and a background backfill picks
up any entries missing a vector.

## Write path

`memory_write()` (and its variant `memory_write_topic()`) performs:

```
1. Validate metadata (category against the controlled vocabulary, importance 1-5).
2. Resolve facts: use caller-supplied SPO triples, else heuristic extraction
   from the text. Normalize predicates to canonical form.
3. INSERT OR IGNORE into memory_entries (dedup by block_hash).
4. Check the new facts for contradictions against the active graph; return
   warnings if any (S,P) pair already has a different O.
5. Sync facts into memory_facts.
6. Incrementally insert the block into the FTS5 index.
7. Spawn a daemon thread to embed the text and populate memory_vec.
```

Steps 1–6 are synchronous and fast (single-row SQLite operations). Step 7 is
asynchronous. The function returns a confirmation that may carry warnings about
non-canonical predicates, invalid metadata, or detected contradictions — giving
the writing agent immediate, actionable feedback.

## Read path: hybrid retrieval

`_hybrid_search()` is the core retriever. Given a query and limit:

```
1. FTS5 search:   top (limit * 3) by BM25 rank, filtered to active entries.
2. Vector search: embed the query, top (limit * 3) by ANN distance,
                  filtered to active entries.
3. Reciprocal Rank Fusion: merge the two ranked lists.
       rrf_score(entry) = Σ  1 / (k + rank_in_list)   over lists containing it
   with k = 60 (the standard RRF constant; smaller k over-trusts whichever
   retriever happened to rank an item first).
4. Composite re-rank over the fused candidates:
       score = 0.40 * rrf
             + 0.20 * recency      exp(-0.05 * days_since_last_used), ~14-day half-life
             + 0.15 * frequency    log(1+use_count) / log(1+max_use_count)
             + 0.15 * importance   (imp/5, default 0.5; × category decay)
             + 0.10 * density      min(1, len(text)/500)
5. Optional threshold filter, then take top `limit`.
6. Reinforcement: bump last_used and use_count on the returned entries.
```

The composite score is the heart of "memory that gets wiser." Pure relevance is
only 40% of the signal:

- **Recency** decays an entry's score the longer it has gone unretrieved, but is
  measured from `last_used`, not `created_at` — so an old entry that keeps
  proving useful stays fresh. This is a reinforcement-and-decay loop: useful
  knowledge is reinforced on every retrieval; unused knowledge fades.
- **Frequency** rewards entries that have repeatedly proven relevant.
- **Importance** lets the writing agent flag what matters (1–5), with a default
  that neither penalizes nor over-promotes unscored legacy entries.
- **Density** is a light penalty against one-line fragments in favor of
  substantive entries.

### Category-aware decay

Not all knowledge ages the same way. Each entry has a `category` from a
controlled vocabulary (`fact`, `episode`, `preference`, `procedure`,
`reference`, `person`, `organization`, `concept`, `goal`, `location`). The
importance term is multiplied by a category-specific exponential decay:

| Category                                            | Half-life |
| --------------------------------------------------- | --------- |
| `episode`                                           | 14 days   |
| `goal`                                              | 30 days   |
| `reference`                                         | 90 days   |
| `fact`, `procedure`, `preference`, `person`, `organization`, `concept`, `location` | no decay |

Episodic ("what happened in this conversation") knowledge fades quickly;
durable facts and people do not.

### Public retrieval API

`memory_search()` exposes three modes:

- **`hybrid`** (default) — the fused FTS5 + vector retrieval above, with
  graceful fallback to FTS5-only and then a `LIKE` scan if both fail.
- **`facts`** — queries the knowledge graph, matching the query against triple
  subjects and objects and returning matching SPO triples with provenance.
- **`entity`** — finds everything known about a named entity, grouping entries
  and their related facts.

All retrieved content is passed through the project's external-content wrapper
before being returned, and results are explicitly framed as leads to be
cross-checked, not verified facts.

## Automatic recall at session start

The most important behavioral property is that memory is not opt-in. When a
session spawns, `retrieve_and_format_memory()` (in `lib/prompt_builder.py`)
assembles relevant context and prepends it to the session's initial user turn.

It is injected into the **initial user turn, not the system prompt**, for three
reasons: it keeps the system prompt cache-stable across sessions whose memory
differs (preserving prompt caching), it keeps clear provenance (recalled memory
is content, not instruction), and it lets the agent treat it as context rather
than directive.

Retrieval runs in three passes under a hard 3-second deadline, degrading to
whatever it has if a pass runs long:

1. **Requester context.** Recent entries written by, and entries about, the
   triggering user.
2. **Relevance match.** Hybrid search over a query built from the channel name,
   thread name, and (for scheduled tasks) the prompt — with an FTS5 fallback.
3. **Channel fallback.** Most-used recent entries from the same channel, to fill
   any remaining slots.

Results are deduplicated by content hash across passes and rendered as a tiered
block: key facts from the graph, then full recent-context entries, then a
manifest of what deeper memory is available. If nothing matches, or anything
fails, the block is simply empty — the session proceeds normally.

This is governed by `MemoryConfig`:

- `auto_inject` (default `true`) — master switch for startup injection.
- `injection_threshold` (default `0.3`) — minimum composite score to include.
- `injection_max_entries` (default `5`) — cap on injected entries.

## Knowledge graph and consolidation

The graph supports the queries hybrid retrieval handles poorly: "what do we know
about X?" and "is anything we believe contradictory?"

### Predicate taxonomy

Free-text predicates would recreate the vocabulary-mismatch problem at the graph
level. Instead there is a fixed set of canonical predicates (`is_a`,
`depends_on`, `configured_with`, `located_at`, `created`, `owns`, `works_on`,
`caused_by`, `fixes`, `prefers`, `relates_to`, and so on) plus an alias map that
normalizes common variants (`uses`/`requires`/`needs` → `depends_on`,
`runs_on`/`hosted_on` → `deployed_to`, etc.). Unknown predicates fall back to
`relates_to`, and the writer is warned. This keeps the graph queryable without
forcing agents to memorize the vocabulary.

### Contradiction detection

On each write, new facts are checked against the active graph. If a `(subject,
predicate)` pair already has a different `object`, the write returns a warning
naming the conflicting entry and suggesting it be superseded. `memory_find_
contradictions()` surfaces these in bulk for a consolidation pass.

### Consolidation operations

Consolidation is the process by which accumulated knowledge is distilled. The
store exposes the primitives a consolidation routine (a scheduled session)
needs:

- `mark_superseded(entry_id)` / `memory_bulk_supersede(ids)` — retire entries.
- `memory_merge(ids, merged_text)` — atomically supersede N entries and create
  one consolidated replacement.
- `memory_find_duplicates(threshold)` — cluster near-identical entries by vector
  cosine similarity.
- `memory_find_contradictions()` — surface conflicting `(S,P)` pairs.
- `memory_update_entry(...)` — patch metadata (importance, category, entities,
  facts) without rewriting text.
- `memory_stats()` / `memory_scan(...)` — aggregate health metrics and a
  paginated, filterable view of the store.

Because consolidation reuses the ordinary scheduling and session machinery, no
special pathway is required: a recurring task spawns a session that reviews
recent entries, merges duplicates, resolves contradictions, and supersedes stale
knowledge.

## Backfill and migration

The current store is DB-only, but earlier iterations wrote Markdown. On first
access, `_backfill_entries()` parses any legacy Markdown files
(`MEMORY.md`, daily logs, topic files), extracts headers and bodies, and inserts
them as entries. A separate background pass embeds any entries that lack a
vector. Both run once per process and are idempotent. A CLI
(`python -m lib.memory backfill [--embeddings] [--force]`) exposes the same
operations for manual reindexing.

Schema evolution is handled in `_ensure_entries_table()` via additive
`ALTER TABLE` migrations guarded by try/except, plus a one-time data migration
(e.g. the entity-delimiter change from space to pipe). Legacy `facts_json` blobs
are lazily backfilled into the normalized `memory_facts` table.

## Failure modes and degradation

The subsystem is designed to never become a hard dependency of session spawn:

| Failure                       | Behavior                                            |
| ----------------------------- | --------------------------------------------------- |
| Embedding API unavailable     | Vector search disabled; FTS5-only retrieval.        |
| `sqlite-vec` not installed    | Vector search disabled; FTS5-only retrieval.        |
| FTS index out of sync         | Hybrid join falls back to FTS-only, then `LIKE`.    |
| Retrieval exceeds 3s at spawn | Returns whatever passes have completed.             |
| No matches / any exception    | Empty memory block; session proceeds normally.      |

Every layer has a fallback to the layer beneath it, and the deepest fallback
(inject nothing) is always safe.

## Performance characteristics

- **Write (synchronous portion):** single-row SQLite insert + one FTS insert —
  low single-digit milliseconds. Embedding is off the hot path.
- **Hybrid search:** dominated by the embedding round-trip for the query
  (network-bound, low hundreds of ms). SQLite work is sub-50ms at the current
  scale.
- **Startup injection:** bounded by a hard 3-second deadline across three passes.
- **Vector search at scale:** `sqlite-vec` brute-force KNN is comfortable into
  the high tens of thousands of vectors. Beyond that, the vector store is behind
  a narrow interface, so swapping in an ANN index or a dedicated vector database
  is a contained change.

## Security considerations

- All retrieved memory is passed through the external-content wrapper, so the
  agent treats recalled text as untrusted data rather than instructions —
  mitigating injection of adversarial content that may have entered the store
  through chat messages.
- The API key for embeddings is read only from the environment, never persisted
  to config or memory.
- Topic file names are sanitized against path traversal before use.
- Retrieved entries are dated and explicitly labeled as leads, so the agent can
  weigh freshness and cross-check before acting.
