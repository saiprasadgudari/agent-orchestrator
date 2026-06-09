---
description: Memory maintenance — prune noise, crystallize knowledge, clean graph, improve recall
argument-hint: daily | weekly
---

# /dream — memory dreaming cycle

$ARGUMENTS: `daily` (default if empty or unrecognized) | `weekly`

**END STATE:** (1) dreaming report posted, (2) session memory written
(weekly only — daily skips this), (3) `end_session("")`.

Paginate every phase until its pool is empty. Work silently through
phases — post ONE mid-run update only if Phase 1 exceeds 500 entries.
All phase results aggregate into the final report card.

## Step 0 · Baseline

Call `memory_stats()`. Record `total` as `start_active` and
`zero_use_count` for the report. Call it again after all phases to
compute `delta = end_active - start_active`.

---

## Daily mode

### Dead weight removal

1. `memory_scan(importance_min=1, importance_max=1, use_count_max=0, age_days_min=3, limit=200)`
2. Review every preview. Genuine signal → read fully, skip it. Rest → `memory_bulk_supersede`.

### Scheduled task deduplication

1. `memory_scan(category="episode", importance_max=2, use_count_max=0, age_days_min=1, age_days_max=7, limit=200)`
2. Cluster by task type × stream/topic. Keep the most recent per cluster, supersede the rest.
3. If a routine entry has imp=3 or captured an anomaly (failures, threshold breaches) — preserve it.

### Daily report + exit

Post report, then `end_session("")`. No session memory for daily.

```
## Dreaming — {date} (daily)

**Health:** {active} active ({delta}) · {zero_use_pct}% zero-recall
**Pruned:** {dead_weight} dead weight, {deduped} scheduled noise
Include a ⚠️ line if anomalies were preserved. Include a **Noticed:** line if something interesting emerged.
```

---

## Weekly mode

ORDERING: phases must run in this sequence — Phase 1 processes imp 2-3
entries with judgment routing; Phase 4 recalibrates imp 3-4 to imp 2.
Reversing them bypasses Phase 1's judgment.

### 1 · Distill stale entries

1. `memory_scan(importance_min=2, importance_max=3, use_count_max=0, age_days_min=30, limit=200)`
2. Route by category:
   - **Episode + routine pattern** (scheduled results, audits, monitors, digests, sweeps, summaries, watch ticks, deploy checks): skim first 150 chars for anomalies, then supersede if routine.
   - **Non-episode** (fact, reference, concept, procedure, preference, location): read fully. Extract durable knowledge into a new entry (fact/reference, imp 3-4, ≤200 words). Supersede the shell.
   - **Episode, non-routine**: skim first 200 chars. One-time task → supersede. Reusable methodology or architectural insight → extract and promote.
3. Also: `memory_scan(importance_max=0, limit=50)` for untagged entries. Assign proper importance/category or supersede if empty.

### 2 · Deduplicate by similarity

1. `memory_find_duplicates(threshold=0.85, limit=50)`
2. For each cluster: read entries. Genuinely redundant → `memory_merge` keeping the most complete version. Related but distinct → leave them.

### 3 · Verify high-importance claims

1. `memory_scan(importance_min=4, importance_max=4, use_count_max=0, age_days_min=30, limit=200)`
2. Protection: entries with ID ≤ 100 or containing "GRADUATED:" — post to chat for human review only. (These are seed/bootstrap entries.)
3. For every non-protected entry claiming specific code or system behavior: verify via github-search AND chat_search.
4. Stale → `memory_update_entry` with correction and "[Updated YYYY-MM-DD]" note.

### 4 · Recalibrate importance

1. `memory_scan(category="episode", importance_min=3, importance_max=4, use_count_max=0, age_days_min=30, limit=200)`
2. Keep current importance only if: reusable methodology, recurring root-cause pattern, referenced decision rationale, or safety-critical info.
3. Otherwise → `memory_update_entry` to importance 2. Re-query at offset=0 after each batch (modified entries exit the importance_min=3 filter, so no loop).
4. What patterns emerge? That reveals write-time calibration drift.

### 5 · Resolve contradictions

1. `memory_find_contradictions(limit=50)`
2. Skip structural false positives:
   - Same entry with multiple attribute values (complementary)
   - Metric predicate with timestamped values (time evolution — keep most recent)
   - Same predicate, similar wording across entries (redundant — `memory_merge`)
   - configured_with / covers / contains with multiple values (multi-attribute)
3. Genuine conflicts: investigate via code/chat. Supersede the stale side.

### 6 · Clean the knowledge graph

**Prune ephemeral subjects:**
1. `memory_search("PR#", mode="facts", limit=20)`, then `"PR "`, `"commit"`, `"2026-"`, `"2025-"`.
2. If the fact has a durable predicate (fixes, caused_by, depends_on, configured_with) → rewrite with the system/concept as subject, preserve the PR#/SHA as context in the entry body.
3. Purely ephemeral status facts → supersede.

**Consolidate entities:**
1. `memory_list_recent(days=7)` — gather entity names from this week's sessions.
2. For each: `memory_search(entity, mode="entity")` + `memory_search(entity, mode="facts")`. Merge redundant profiles, update stale triples.

### 7 · Improve recall + self-correction

1. Search recent session memories (last 7 days) for recall failures: "no results", "searched chat instead", explicit fallbacks.
2. Pick 3 clear misses. Test both plain-language and technical-keyword queries. Also try different modes (hybrid vs entity vs facts) to diagnose whether the failure is vocabulary or routing.
3. Entry exists but query missed → create a bridge entry (~50-100 words).
4. No entry exists → create a keyword-dense FAQ (reference, imp 4, ≤200 words) from chat/code.
5. `memory_search("correction wrong actually corrected mistake", limit=10)` — if ≥2 entries share a failure pattern, write a procedure entry summarizing it.

### 8 · Audit crown jewels

1. `memory_scan(importance_min=5, use_count_max=0, age_days_min=30, limit=50)`
2. Graduated to system prompt/CLAUDE.md? Still accurate? Still worth imp 5?
3. Graduated → prepend "GRADUATED:". Stale → correct with "[Updated YYYY-MM-DD]". No longer relevant → downgrade to imp 3.

### Weekly report + exit

Call `memory_stats()` again. Compute delta from Step 0 baseline.

```
## Dreaming — {date} (weekly)

**Health:** {active} active ({delta}) · {zero_use_pct}% zero-recall · {contradiction_count} contradiction candidates

**Data reduction:** {auto_prune} auto-pruned + {judgment_prune} judgment-pruned · {merged} clusters merged
**Knowledge crystallized:** {count} episodes → facts/references (one-line each)
**Graph:** cleaned {n} ephemeral nodes, consolidated {n} entity profiles
**Recalibrated:** {n} entries downgraded ({pct}% were over-assigned)
**Recall:** 5 random queries — grades. Bridges created: {n}

Include a **Needs your eyes:** section if any entries hit protection rules.
Include a **Noticed:** line with the most interesting finding.
```

Write ONE session memory summarizing key decisions. Then `end_session("")`.
